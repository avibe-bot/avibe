"""Sound, fail-closed Python Test Impact Analysis (TIA) for fast PRs.

Selects a minimal, verified unit-test subset on 1 runner (4 prefork lanes) for
eligible portfolio PRs (`FAST_PR_ENABLED=true`):
- test-only PRs (`tests/**/test_*.py`)
- `ios/` contract-only PRs
- eligible `ui/src/**` and `ui/design/**` PRs via dynamically discovered
  AST + path-literal `ui/`-reader closures
- leaf product Python PRs (`core/`, `modules/`, `vibe/`) with bounded reverse
  AST + literal dependency closures

Non-negotiable fail-closed invariants:
- `MASTER_FULL`, `MG_THIN`, and PRs without `FAST_PR_ENABLED=true` ALWAYS run
  the full suite (`mode="full"`).
- Any non-routable, unknown, shared/config/storage/migration/security/auth/
  Vault/device-cutover, symlink, risky/config `ui/` root, or deleted non-test
  Python/`ios/` file ALWAYS falls back to `mode="full"`.
- A deleted `tests/**/test_*.py` file is eligible only if it has zero reverse
  importers/references in the repository and zero scenario-catalog citations;
  a deleted eligible `ui/` file fails closed if cited in any scenario catalog.
- Zero selected files, > 80 selected files, > 520s estimated weight, or any
  AST parse error ALWAYS fails closed to `mode="full"`.

Stdlib-only: executed inside the `changes` job before third-party dependencies
are installed.
"""
from __future__ import annotations

import ast
from collections import deque
from dataclasses import dataclass
import json
from pathlib import Path, PurePosixPath
import posixpath
import re
import statistics

from scripts.ci_docs_only import Scope, narrative_path, well_formed
from scripts.ci_unit_test_shards import (
    DEFAULT_PLANNING_WEIGHTS_PATH,
    DEFAULT_TIMINGS_PATH,
    discover_unit_test_files,
    load_timings,
    structural_weight,
)

MAX_SELECTED_FILES = 80
# 520s cumulative file weight across 4 parallel prefork lanes is ~130s wall time
# on 1 runner (still ~3x faster than an 8-shard full run, with headroom above
# the refreshed post-Wave-4 36-file iOS contract suite at ~404s and UI i18n closures).
MAX_SELECTED_WEIGHT_SECONDS = 520.0
DEFAULT_UNMEASURED_SCALE = 0.02

RUNTIME_MAP_SCHEMA_VERSION = 1
AST_DRIFT_GUARD_VERSION = 1
MAX_UNMEASURED_TESTS = 20
_HEX_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")

# Product Python package roots eligible for sound AST dependency-signature
# drift verification when modified in place on `master` between
# `artifact.source_commit..base_sha`. (`config/` holds global feature flags and
# runtime defaults and is therefore always fail-closed.)
AST_DRIFT_VERIFIABLE_PRODUCT_ROOTS = (
    "core/",
    "modules/",
    "vibe/",
    "storage/",
)
# Subtrees under product roots that are NEVER exempt from drift invalidation.
AST_DRIFT_NEVER_EXEMPT_PREFIXES = (
    "storage/alembic/",
)

# Paths whose modification on `master` between `artifact.source_commit..base_sha`
# invalidates runtime-map narrowing globally (falling back to static-AST / full).
RUNTIME_MAP_INVALIDATOR_PREFIXES = (
    ".github/",
    "scripts/ci_",
    "tests/fixtures/",
    "tests/scenario_harness/",
    "storage/",
    "config/",
)
RUNTIME_MAP_INVALIDATOR_FILES = frozenset({
    "pytest.ini",
    "setup.py",
    "setup.cfg",
    "conftest.py",
    "scripts/ci_unit_test_lanes.py",
    "scripts/ci_pytest_metrics.py",
    "scripts/ci_unit_test_shards.py",
    "scripts/build_python_tia_runtime_map.py",
    "scripts/fetch_python_tia_runtime_map.py",
})

PYTHON_GRAPH_ROOTS = (
    "core",
    "modules",
    "vibe",
    "storage",
    "config",
    "tests",
    "ios",
    "scripts",
)
ELIGIBLE_PRODUCT_ROOTS = ("core/", "modules/", "vibe/")
ELIGIBLE_UI_PREFIXES = ("ui/src/", "ui/design/")
# Risky/config/native/desktop-bridge UI paths that always fail closed to the
# full 8-shard Python unit suite even though they live under `ui/src/`.
PROTECTED_UI_PREFIXES = (
    "ui/src/i18n/desktop/",
    "ui/src/desktop/",
    "ui/src/lib/native",
    "ui/src/lib/useNative",
)
PROTECTED_UI_FILES = frozenset({
    "ui/src/index.css",
    "ui/src/lib/desktopShell.ts",
    "ui/src/lib/applicationRoutes.ts",
    "ui/src/apps/nativeWindowCloseGuard.ts",
    "ui/src/pet/petBridge.ts",
})

# Paths that always require the full 8-shard unit suite on PRs.
ALWAYS_FULL_PREFIXES = (
    ".github/",
    "scripts/",
    "config/",
    "storage/",
    "skills/",
    "npm/",
    "patches/",
    "packaging/",
    "assets/",
    "docs/plans/",
    "desktop/",
    "tests/e2e/",
    "tests/fixtures/",
    "tests/scenario_harness/",
)
ALWAYS_FULL_FILES = frozenset({
    "pyproject.toml",
    "uv.lock",
    "main.py",
    "hatch_build.py",
    "hatch_exact_peer.py",
    "install.sh",
    "install.ps1",
    "Dockerfile",
    ".pre-commit-config.yaml",
    "tests/conftest.py",
    "tests/__init__.py",
    "tests/hang_guard.py",
    "tests/network_guard.py",
    "tests/process_reaper.py",
    "tests/fake_pid_helpers.py",
    "tests/ui_server_test_helpers.py",
    "tests/cli_control_support.py",
    "tests/_fast_sqlite_fixture.py",
})

# Security, auth, Vault, signing, pairing, device-cutover, and core runtime
# product files that must never narrow test execution.
SENSITIVE_PRODUCT_PREFIXES = (
    "core/auth",
    "core/vault",
    "core/device_",
    "core/handlers/vault",
    "core/handlers/device",
    "vibe/binding",
    "vibe/device_",
    "vibe/restart_",
)
SENSITIVE_PRODUCT_FILES = frozenset({
    "core/private_fs.py",
    "core/agent_auth_service.py",
    "core/control_ipc.py",
    "core/controller.py",
    "core/internal_server.py",
    "core/managed_runtime.py",
    "vibe/authorization.py",
    "vibe/permissions.py",
    "vibe/remote_access.py",
    "vibe/upgrade.py",
    "vibe/runtime.py",
    "vibe/api.py",
    "vibe/ui_server.py",
    "vibe/cli.py",
    "vibe/paths.py",
    "vibe/personal_claims.py",
    "vibe/account_session_revoke.py",
    "vibe/account_signout_worker.py",
    "vibe/ui_compat.py",
    "vibe/declared_proxy.py",
    "vibe/direct_ingress.py",
    "vibe/network_position.py",
    "vibe/instance_address.py",
})
SENSITIVE_PRODUCT_NAME_RE = re.compile(
    r"auth|sign.?in|log.?in|log.?out|sign.?out|admission|onboard|pairing|binding|"
    r"passkey|credential|remote.?access|device.?(?:claim|trust|cutover)|"
    r"access.?token|vault|sandbox|signing|alembic|migrat",
    re.I,
)

# Repo-wide tests that scan `tests/**/*.py` and must run on any test change.
TESTS_TREE_GUARD_TESTS = (
    "tests/test_ci_docs_only.py",
    "tests/test_ci_scope.py",
    "tests/test_ci_tmpfs_tmpdir.py",
    "tests/test_device_import_integrity.py",
)

# Repo-wide architecture/policy tests that scan product Python packages via
# rglob/os.walk/git ls-files. Guarded against drift by tests/test_ci_python_tia.py.
PRODUCT_TREE_GUARD_TESTS: dict[str, tuple[str, ...]] = {
    "tests/test_device_import_integrity.py": ("core", "modules", "vibe", "storage", "config", "scripts", "tests"),
    "tests/test_i18n_backend_keys.py": ("config", "core", "modules", "storage", "vibe"),
    "tests/test_message_delivery_authority.py": ("core", "modules", "storage", "vibe"),
    "tests/test_vibe_agent_model_prefill.py": ("config", "core", "modules", "vibe", "scripts"),
    "tests/test_backend_registration_contract.py": ("config", "core", "modules", "vibe", "storage", "scripts"),
    "tests/test_device_registry_open_inventory.py": ("vibe", "config", "core", "modules", "storage"),
    "tests/test_service_readiness.py": ("config", "core", "modules", "storage", "vibe"),
    "tests/test_runtime_service_lock.py": ("config", "core", "modules", "storage", "vibe", "scripts"),
    "tests/test_model_hub_structure_guards.py": ("core", "modules", "vibe", "storage", "config"),
    "tests/test_event_loss_is_never_silent.py": ("core", "vibe"),
    "tests/test_native_login_structure_guards.py": ("core", "vibe"),
    "tests/test_queued_message_writer_policy.py": ("core", "storage", "vibe"),
}

SCENARIO_CITATION_TEST = "tests/scenarios/test_catalog_citations.py"
SQLITE_SESSIONS_STORE_TEST = "tests/test_sqlite_sessions_store.py"

_IOS_REF_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])ios/")
_IOS_REF_JOIN_RE = re.compile(r"/\s*['\"]ios['\"]")
_IOS_REF_IMPORT_RE = re.compile(r"\b(?:from|import)\s+ios(?:\.|\b)")
_IOS_ARTIFACT_TOKENS = ("xcstrings", "pbxproj", "InfoPlist")

_REPO_PY_PATH_RE = re.compile(
    r"(?:core|modules|vibe|storage|config|tests|ios|scripts)/[A-Za-z0-9_./-]+\.py"
)
_PY_TOKEN_RE = re.compile(r"[A-Za-z0-9_./-]+\.py")
_REPO_DOTTED_MOD_RE = re.compile(
    r"\b(?:core|modules|vibe|storage|config|tests|ios|scripts)(?:\.[A-Za-z_][A-Za-z0-9_]*)+\b"
)
_SCENARIO_TEST_CITE_RE = re.compile(r"tests/[A-Za-z0-9_./-]+\.py")
_SCENARIO_UI_CITE_RE = re.compile(r"ui/[A-Za-z0-9_./-]+")
_UI_EMBEDDED_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_/@-])(?:\./)?(ui/[A-Za-z0-9_./{}-]*)""")
_UI_REF_WILDCARD_RE = re.compile(r"[*?\[\{]")
_REPO_ROOT_CONVENTION_NAMES = frozenset({"ROOT", "REPO_ROOT"})
_PATH_CTOR_NAMES = frozenset({"Path", "PurePath", "PurePosixPath", "join", "joinpath"})
_SUBPROCESS_CALL_NAMES = frozenset({"run", "check_output", "check_call", "Popen", "call"})


@dataclass(frozen=True)
class TiaPlan:
    """Result of Python unit-test impact analysis."""

    mode: str  # "full" or "selected"
    reason: str
    selected_files: tuple[str, ...] = ()
    estimated_weight_seconds: float = 0.0


@dataclass(frozen=True)
class _RuntimeMapContext:
    """Validated runtime module-to-test map and its commit-drift boundary."""

    source_commit: str
    max_tests_per_module: int
    measured_test_files: tuple[str, ...]
    measured_set: frozenset[str]
    unbounded_set: frozenset[str]
    module_to_tests: dict[str, tuple[int, ...]]
    drifted_set: frozenset[str]
    drifted_non_test_py: frozenset[str]
    reachability_drifted_non_test: frozenset[str]
    reachability_drifted_tests: frozenset[str]
    ast_verified_bounded_tests: frozenset[str]
    unmeasured_tests: frozenset[str]


def is_hex_sha40(value: object) -> bool:
    """Return True if value is a non-zero 40-char lowercase hexadecimal commit SHA."""
    return isinstance(value, str) and _HEX_SHA40_RE.fullmatch(value) is not None and value != "0" * 40


def _is_repo_rel_py_path(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and not value.startswith("/")
        and well_formed(value)
        and value.endswith(".py")
    )


def is_runtime_map_global_invalidator(
    path: str,
    unbounded_modules: set[str] | frozenset[str] = frozenset(),
) -> bool:
    """Return True if a `master` drift path between `source_commit..base_sha` invalidates runtime TIA."""
    if not isinstance(path, str) or not path or not well_formed(path):
        return True
    name = PurePosixPath(path).name
    if name == "conftest.py":
        return True
    if path in ALWAYS_FULL_FILES or path in RUNTIME_MAP_INVALIDATOR_FILES:
        return True
    if path.startswith(RUNTIME_MAP_INVALIDATOR_PREFIXES):
        return True
    if path in unbounded_modules:
        return True
    if (
        path.startswith("tests/")
        and not path.startswith("tests/e2e/")
        and path.endswith(".py")
        and not is_unit_test_path(path)
    ):
        return True
    if path.startswith(AST_DRIFT_VERIFIABLE_PRODUCT_ROOTS) and name == "__init__.py":
        return True
    return False


def is_ast_drift_verifiable_product_module(
    path: str,
    *,
    prefork_baseline: set[str] | frozenset[str] = frozenset(),
) -> bool:
    """Return True if `path` is a product Python module eligible for AST drift verification.

    Strictly excludes build/config/workflow/CI/test infrastructure, Alembic
    migration scripts/env, package `__init__.py`, any `conftest.py`, and
    prefork baseline modules — those are ALWAYS fail-closed non-negotiables.
    """
    if not isinstance(path, str) or not path or not well_formed(path):
        return False
    if not path.endswith(".py"):
        return False
    if not path.startswith(AST_DRIFT_VERIFIABLE_PRODUCT_ROOTS):
        return False
    if path.startswith(AST_DRIFT_NEVER_EXEMPT_PREFIXES):
        return False
    name = PurePosixPath(path).name
    if name in ("__init__.py", "conftest.py"):
        return False
    if path in ALWAYS_FULL_FILES or path in RUNTIME_MAP_INVALIDATOR_FILES:
        return False
    if path in prefork_baseline:
        return False
    return True


_SIG_REPO_PATH_RE = re.compile(
    r"(?:^|(?<![A-Za-z0-9_@.-]))(?:\./)?"
    r"(?:core|modules|vibe|storage|config|tests|ios|scripts|ui|desktop|skills|patches|packaging|assets|\.github)"
    r"/[A-Za-z0-9_./-]+"
)
_SIG_FSTRING_MOD_OR_PATH_RE = re.compile(
    r"(?:\b(?:core|modules|vibe|storage|config|tests|ios|scripts)\."
    r"|(?:^|[^A-Za-z0-9_])(?:core|modules|vibe|storage|config|tests|ios|scripts|ui|desktop|skills|patches|packaging|assets|\.github)/"
    r"|\.py)"
)
_SIG_REGISTRATION_DECORATOR_RE = re.compile(
    r"(?:register|entry_?point|plugin|hook|command|route|api_route|get|post|put|patch|delete|"
    r"websocket|on_event|middleware|tool|handler|adapter|provider|subscriber|listener|task|fixture|callback)",
    re.I,
)
_SIG_PURE_DECORATORS = frozenset({
    "staticmethod",
    "classmethod",
    "property",
    "cached_property",
    "dataclass",
    "lru_cache",
    "cache",
    "overload",
    "override",
    "final",
    "abstractmethod",
    "contextmanager",
    "asynccontextmanager",
    "wraps",
    "total_ordering",
    "singledispatch",
    "singledispatchmethod",
})
_SIG_DYN_CALL_NAMES = frozenset({
    "__import__",
    "import_module",
    "load_python_file",
    "exec",
    "eval",
    "compile",
    "spec_from_file_location",
    "module_from_spec",
    "exec_module",
    "load_module",
    "find_spec",
    "resolve_name",
    "entry_points",
    "run_module",
    "run_path",
    "ScriptDirectory",
    "iter_modules",
    "walk_packages",
    "get_data",
    "find_loader",
    "get_loader",
    "create_subprocess_exec",
    "create_subprocess_shell",
    "glob",
    "rglob",
    "iglob",
    "iterdir",
    "scandir",
    "listdir",
})
_SIG_DYN_PREFIXES = (
    "importlib.",
    "pkgutil.",
    "runpy.",
    "subprocess.",
    "os.system",
    "os.popen",
    "os.walk",
    "os.listdir",
    "os.scandir",
    "os.exec",
    "os.spawn",
    "builtins.__import__",
    "builtins.exec",
    "builtins.eval",
    "builtins.compile",
    "ScriptDirectory.",
    "alembic.script.ScriptDirectory",
    "alembic.command.",
    "sys.modules.",
    "sys.path.",
    "sys.meta_path.",
    "sys.path_hooks.",
)
_SIG_DYN_EXACT_REFS = frozenset({
    "importlib",
    "pkgutil",
    "runpy",
    "subprocess",
    "ScriptDirectory",
    "alembic.script.ScriptDirectory",
})
_SIG_REFLECTIVE_ARG_MODULES = frozenset({
    "importlib",
    "pkgutil",
    "runpy",
    "subprocess",
    "builtins",
    "sys",
    "os",
    "pathlib",
    "alembic",
})
_SIG_PATH_CALL_NAMES = frozenset({
    "open",
    "Path",
    "PurePath",
    "PurePosixPath",
    "PureWindowsPath",
    "PosixPath",
    "WindowsPath",
    "joinpath",
    "with_name",
})
_SIG_PATH_EXACT_CALLEES = frozenset({
    "builtins.open",
    "io.open",
    "pathlib.Path",
    "pathlib.PurePath",
    "pathlib.PurePosixPath",
    "pathlib.PureWindowsPath",
    "pathlib.PosixPath",
    "pathlib.WindowsPath",
    "os.path.join",
})
_SIG_SYS_ATTRS = frozenset({
    "sys.executable",
    "sys.modules",
    "sys.path",
    "sys.meta_path",
    "sys.path_hooks",
})
_SIG_SENSITIVE_STRINGS = frozenset({
    "__import__",
    "import_module",
    "spec_from_file_location",
    "run_module",
    "run_path",
    "sys.modules",
    "PYTHONPATH",
    "PYTHONNOUSERSITE",
    "-I",
    "-S",
    "-E",
})
_SIG_REPO_ROOT_NAMES = frozenset({
    "core",
    "modules",
    "vibe",
    "storage",
    "config",
    "tests",
    "ios",
    "scripts",
    "ui",
    "desktop",
    "skills",
    "patches",
    "packaging",
    "assets",
    ".github",
    "alembic",
    "versions",
})


def _ast_dotted_name(expr: ast.AST) -> str | None:
    parts: list[str] = []
    cur: ast.AST = expr
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        parts.reverse()
        return ".".join(parts)
    return None


def _ast_contains_str_literal(expr: ast.AST) -> bool:
    for node in ast.walk(expr):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value:
            return True
        if isinstance(node, ast.JoinedStr):
            return True
    return False


def has_identical_normalized_ast(
    old_source: bytes,
    new_source: bytes,
    *,
    rel_path: str = "<string>",
) -> bool:
    """Return True iff two Python sources produce 100% identical normalized ASTs.

    Ignores only comments, blank lines, and formatting/whitespace while preserving
    every statement, expression, constant, docstring, annotation, and identifier.
    Raises `SyntaxError` / `ValueError` on unparseable Python so callers fail closed.
    """
    old_tree = ast.parse(old_source, filename=rel_path)
    new_tree = ast.parse(new_source, filename=rel_path)
    return ast.dump(old_tree, include_attributes=False) == ast.dump(new_tree, include_attributes=False)


def extract_python_dependency_signature(
    source: bytes,
    *,
    rel_path: str = "<string>",
) -> tuple[tuple[object, ...], ...]:
    """Extract a canonical, deterministic module-dependency & dynamic-loading AST signature.

    Captures:
    1. Every `ast.Import` and `ast.ImportFrom` anywhere in the AST, tagged with
       its enclosing structural scope (functions, classes, `if`/`try`/`with`/
       `for`/`while`/`match` conditions), preserving exact module, level, names,
       and aliases.
    2. Every dynamic import, module loader, subprocess, `exec`/`eval`/`compile`,
       `sys.executable`/`sys.modules`/`sys.path`/`sys.meta_path` reference or
       mutation, `load_python_file`, `ScriptDirectory`, filesystem-discovery
       call, and `open`/`Path` call or `/` expression with string literals
       (tracking both import aliases and local variable aliases).
    3. Every top-level `__all__`, entry-point / registration decorator, and
       string literal or f-string referencing dotted repo module names, repo
       relative paths, `.py` filenames, or loader/telemetry tokens.

    Raises `SyntaxError` / `ValueError` on unparseable Python so callers fail closed.
    """
    tree = ast.parse(source, filename=rel_path)

    docstrings: set[int] = set()
    aliases: dict[str, set[str]] = {}
    simple_assigns: list[tuple[str, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                docstrings.add(id(node.body[0].value))
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    aliases.setdefault(alias.asname, set()).add(alias.name)
                else:
                    head = alias.name.split(".", 1)[0]
                    aliases.setdefault(head, set()).add(head)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                if alias.name != "*":
                    local = alias.asname or alias.name
                    aliases.setdefault(local, set()).add(f"{node.module}.{alias.name}")
        elif isinstance(node, ast.Assign):
            rhs = _ast_dotted_name(node.value)
            if rhs:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        simple_assigns.append((target.id, rhs))
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            rhs = _ast_dotted_name(node.value)
            if rhs and isinstance(node.target, ast.Name):
                simple_assigns.append((node.target.id, rhs))

    def _expand_dotted(dotted: str | None) -> tuple[str, ...]:
        if not dotted:
            return ()
        out = {dotted}
        parts = dotted.split(".")
        head, tail = parts[0], parts[1:]
        for target in aliases.get(head, ()):
            out.add(".".join([target, *tail]) if tail else target)
        return tuple(sorted(out))

    def _is_dynamic_target(name: str) -> bool:
        leaf = name.rsplit(".", 1)[-1]
        return (
            leaf in _SIG_DYN_CALL_NAMES
            or name in _SIG_DYN_EXACT_REFS
            or name in _SIG_SYS_ATTRS
            or name in _SIG_PATH_EXACT_CALLEES
            or name.startswith(_SIG_DYN_PREFIXES)
        )

    # Propagate local variable aliases to dynamic loaders / sys attrs (bounded passes).
    for _ in range(3):
        added = False
        for lhs, rhs in simple_assigns:
            for exp in _expand_dotted(rhs):
                if _is_dynamic_target(exp) and exp not in aliases.get(lhs, ()):
                    aliases.setdefault(lhs, set()).add(exp)
                    added = True
        if not added:
            break

    records: set[tuple[object, ...]] = set()

    def _visit(node: ast.AST, scope: tuple[tuple[str, ...], ...]) -> None:
        if isinstance(node, ast.Import):
            for alias in node.names:
                records.add(("import", scope, alias.name, alias.asname or ""))
            return
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                records.add(
                    ("import_from", scope, node.level, node.module or "", alias.name, alias.asname or "")
                )
            return
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                dec_expr = dec.func if isinstance(dec, ast.Call) else dec
                dec_dotted = _ast_dotted_name(dec_expr) or ""
                dec_leaf = dec_dotted.rsplit(".", 1)[-1] if dec_dotted else ""
                if (
                    (scope == () and dec_leaf not in _SIG_PURE_DECORATORS)
                    or bool(_SIG_REGISTRATION_DECORATOR_RE.search(dec_dotted))
                ):
                    records.add(("decorator", scope, node.name, ast.dump(dec, include_attributes=False)))
                _visit(dec, scope)

            if isinstance(node, ast.ClassDef):
                for base in node.bases:
                    _visit(base, scope)
                for kw in node.keywords:
                    _visit(kw, scope)
                for tp in getattr(node, "type_params", ()):
                    _visit(tp, scope)
                sub_scope = (*scope, ("class", node.name))
            else:
                _visit(node.args, scope)
                if node.returns is not None:
                    _visit(node.returns, scope)
                for tp in getattr(node, "type_params", ()):
                    _visit(tp, scope)
                kind = "async_def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                sub_scope = (*scope, (kind, node.name))

            for stmt in node.body:
                _visit(stmt, sub_scope)
            return

        if isinstance(node, ast.If):
            _visit(node.test, scope)
            test_dump = ast.dump(node.test, include_attributes=False)
            for stmt in node.body:
                _visit(stmt, (*scope, ("if", test_dump)))
            for stmt in node.orelse:
                _visit(stmt, (*scope, ("else", test_dump)))
            return

        if isinstance(node, ast.Try) or (hasattr(ast, "TryStar") and isinstance(node, ast.TryStar)):
            for stmt in node.body:
                _visit(stmt, (*scope, ("try",)))
            for handler in node.handlers:
                handler_type = ast.dump(handler.type, include_attributes=False) if handler.type else ""
                if handler.type is not None:
                    _visit(handler.type, scope)
                for stmt in handler.body:
                    _visit(stmt, (*scope, ("except", handler_type)))
            for stmt in node.orelse:
                _visit(stmt, (*scope, ("try_else",)))
            for stmt in node.finalbody:
                _visit(stmt, (*scope, ("finally",)))
            return

        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                _visit(item, scope)
            for stmt in node.body:
                _visit(stmt, (*scope, ("with",)))
            return

        if isinstance(node, (ast.For, ast.AsyncFor)):
            _visit(node.target, scope)
            _visit(node.iter, scope)
            for stmt in node.body:
                _visit(stmt, (*scope, ("for",)))
            for stmt in node.orelse:
                _visit(stmt, (*scope, ("for_else",)))
            return

        if isinstance(node, ast.While):
            _visit(node.test, scope)
            for stmt in node.body:
                _visit(stmt, (*scope, ("while",)))
            for stmt in node.orelse:
                _visit(stmt, (*scope, ("while_else",)))
            return

        if hasattr(ast, "Match") and isinstance(node, ast.Match):
            _visit(node.subject, scope)
            for case in node.cases:
                _visit(case.pattern, scope)
                if case.guard is not None:
                    _visit(case.guard, scope)
                pat_dump = ast.dump(case.pattern, include_attributes=False)
                guard_dump = ast.dump(case.guard, include_attributes=False) if case.guard is not None else ""
                for stmt in case.body:
                    _visit(stmt, (*scope, ("match_case", pat_dump, guard_dump)))
            return

        if scope == ():
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets
            ):
                records.add(("dunder_all", ast.dump(node, include_attributes=False)))
            elif (
                isinstance(node, (ast.AnnAssign, ast.AugAssign))
                and isinstance(node.target, ast.Name)
                and node.target.id == "__all__"
            ):
                records.add(("dunder_all", ast.dump(node, include_attributes=False)))

        if isinstance(node, (ast.Assign, ast.AugAssign, ast.Delete)):
            targets = node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [node.target]
            for target in targets:
                base = target.value if isinstance(target, ast.Subscript) else target
                if any(exp in _SIG_SYS_ATTRS for exp in _expand_dotted(_ast_dotted_name(base))):
                    records.add(("sys_mut", scope, ast.dump(node, include_attributes=False)))

        if isinstance(node, ast.Call):
            raw_dotted = _ast_dotted_name(node.func)
            expanded = _expand_dotted(raw_dotted)
            leaf = raw_dotted.rsplit(".", 1)[-1] if raw_dotted else ""
            if scope == () and raw_dotted and raw_dotted.startswith("__all__."):
                records.add(("dunder_all", ast.dump(node, include_attributes=False)))

            is_dyn = (
                leaf in _SIG_DYN_CALL_NAMES
                or any(
                    exp in _SIG_DYN_EXACT_REFS or exp.startswith(_SIG_DYN_PREFIXES)
                    for exp in expanded
                )
            )
            if not is_dyn:
                all_args = (*node.args, *(kw.value for kw in node.keywords))
                for idx, arg in enumerate(all_args):
                    arg_expanded = _expand_dotted(_ast_dotted_name(arg))
                    if any(exp in _SIG_SYS_ATTRS or exp in _SIG_DYN_EXACT_REFS for exp in arg_expanded):
                        is_dyn = True
                        break
                    if (
                        idx == 0
                        and leaf in {"getattr", "setattr", "delattr", "vars"}
                        and any(exp in _SIG_REFLECTIVE_ARG_MODULES for exp in arg_expanded)
                    ):
                        is_dyn = True
                        break

            if is_dyn:
                records.add(("dyn_call", scope, ast.dump(node, include_attributes=False)))
            elif leaf in _SIG_PATH_CALL_NAMES or any(exp in _SIG_PATH_EXACT_CALLEES for exp in expanded):
                check_exprs: list[ast.AST] = []
                if leaf == "open":
                    if isinstance(node.func, ast.Attribute) and not any(
                        exp in {"builtins.open", "io.open"} for exp in expanded
                    ):
                        check_exprs.append(node.func.value)
                    else:
                        if node.args:
                            check_exprs.append(node.args[0])
                        for kw in node.keywords:
                            if kw.arg == "file":
                                check_exprs.append(kw.value)
                else:
                    check_exprs.extend(node.args)
                if any(_ast_contains_str_literal(expr) for expr in check_exprs):
                    records.add(("path_call", scope, ast.dump(node, include_attributes=False)))

        elif isinstance(node, ast.Attribute):
            for exp in _expand_dotted(_ast_dotted_name(node)):
                if (
                    exp in _SIG_SYS_ATTRS
                    or exp in _SIG_DYN_EXACT_REFS
                    or exp.startswith(_SIG_DYN_PREFIXES)
                ):
                    records.add(("dyn_attr", scope, exp))

        elif isinstance(node, ast.Name):
            for exp in _expand_dotted(node.id):
                if exp in _SIG_SYS_ATTRS or exp in {"ScriptDirectory", "alembic.script.ScriptDirectory"}:
                    records.add(("dyn_name", scope, exp))

        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            if isinstance(node.right, ast.Constant) and isinstance(node.right.value, str):
                rv = node.right.value
                if ".py" in rv or "/" in rv or rv in _SIG_REPO_ROOT_NAMES:
                    records.add(("path_div", scope, ast.dump(node, include_attributes=False)))
            elif isinstance(node.right, ast.JoinedStr):
                records.add(("path_div", scope, ast.dump(node, include_attributes=False)))

        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            txt = node.value
            if txt in _SIG_SENSITIVE_STRINGS:
                records.add(("sens_str", scope, txt))
            if "." in txt:
                for match in _REPO_DOTTED_MOD_RE.findall(txt):
                    records.add(("dotted_mod", scope, match))
                if ".py" in txt:
                    for match in _PY_TOKEN_RE.findall(txt):
                        records.add(("py_tok", scope, match))
            if "/" in txt:
                for match in _SIG_REPO_PATH_RE.findall(txt):
                    records.add(("repo_path", scope, match))

        elif isinstance(node, ast.JoinedStr):
            joined = "".join(
                val.value if isinstance(val, ast.Constant) and isinstance(val.value, str) else "{}"
                for val in node.values
            )
            if _SIG_FSTRING_MOD_OR_PATH_RE.search(joined):
                records.add(("fstr_ref", scope, ast.dump(node, include_attributes=False)))

        for child in ast.iter_child_nodes(node):
            _visit(child, scope)

    _visit(tree, ())
    return tuple(sorted(records))


def validate_runtime_map_payload(payload: object) -> tuple[dict | None, str]:
    """Validate a `python-tia-runtime-map.json` payload (schema v1).

    Returns `(normalized_dict, "")` on success or `(None, reason)` on any schema,
    type, bounds, or invariant violation.
    """
    if not isinstance(payload, dict):
        return None, "payload must be a JSON object"
    schema_version = payload.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != RUNTIME_MAP_SCHEMA_VERSION:
        return None, f"unsupported schema_version={schema_version!r}"
    source_commit = payload.get("source_commit")
    if not is_hex_sha40(source_commit):
        return None, f"invalid source_commit={source_commit!r}"
    max_tests = payload.get("max_tests_per_module")
    if isinstance(max_tests, bool) or not isinstance(max_tests, int) or max_tests < 1:
        return None, f"invalid max_tests_per_module={max_tests!r}"

    raw_measured = payload.get("measured_test_files")
    if not isinstance(raw_measured, list) or not raw_measured:
        return None, "measured_test_files must be a non-empty list"
    measured_seen: set[str] = set()
    measured_files: list[str] = []
    for entry in raw_measured:
        if not isinstance(entry, str) or not is_unit_test_path(entry):
            return None, f"invalid measured_test_files entry={entry!r}"
        if entry in measured_seen:
            return None, f"duplicate measured_test_files entry={entry!r}"
        measured_seen.add(entry)
        measured_files.append(entry)

    raw_prefork = payload.get("prefork_baseline_modules")
    if not isinstance(raw_prefork, list):
        return None, "prefork_baseline_modules must be a list"
    prefork_set: set[str] = set()
    for entry in raw_prefork:
        if not _is_repo_rel_py_path(entry):
            return None, f"invalid prefork_baseline_modules entry={entry!r}"
        prefork_set.add(entry)

    raw_unbounded = payload.get("unbounded_modules")
    if not isinstance(raw_unbounded, list):
        return None, "unbounded_modules must be a list"
    unbounded_set: set[str] = set()
    for entry in raw_unbounded:
        if not _is_repo_rel_py_path(entry):
            return None, f"invalid unbounded_modules entry={entry!r}"
        unbounded_set.add(entry)
    if not prefork_set <= unbounded_set:
        return None, "prefork_baseline_modules must be a subset of unbounded_modules"

    raw_mapping = payload.get("module_to_tests")
    if not isinstance(raw_mapping, dict):
        return None, "module_to_tests must be an object"
    num_measured = len(measured_files)
    normalized_mapping: dict[str, tuple[int, ...]] = {}
    for mod, raw_indices in raw_mapping.items():
        if not _is_repo_rel_py_path(mod):
            return None, f"invalid module_to_tests key={mod!r}"
        if mod in unbounded_set:
            return None, f"module {mod!r} appears in both module_to_tests and unbounded_modules"
        if not isinstance(raw_indices, list) or not raw_indices or len(raw_indices) > max_tests:
            return None, f"invalid test index list for module {mod!r}"
        seen_idx: set[int] = set()
        cleaned: list[int] = []
        for idx in raw_indices:
            if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0 or idx >= num_measured:
                return None, f"out-of-range test index {idx!r} for module {mod!r}"
            if idx not in seen_idx:
                seen_idx.add(idx)
                cleaned.append(idx)
        normalized_mapping[mod] = tuple(sorted(cleaned))

    return {
        "schema_version": RUNTIME_MAP_SCHEMA_VERSION,
        "source_commit": source_commit,
        "source_run_id": str(payload.get("source_run_id", "")),
        "max_tests_per_module": max_tests,
        "measured_test_files": tuple(measured_files),
        "prefork_baseline_modules": frozenset(prefork_set),
        "unbounded_modules": frozenset(unbounded_set),
        "module_to_tests": normalized_mapping,
        "fetch_context": payload.get("fetch_context"),
    }, ""


def _reverse_closure(reverse: dict[str, set[str]], seeds: list[str] | tuple[str, ...]) -> set[str]:
    visited: set[str] = set(seeds)
    queue: deque[str] = deque(seeds)
    while queue:
        current = queue.popleft()
        for dep in reverse.get(current, ()):
            if dep not in visited:
                visited.add(dep)
                queue.append(dep)
    return visited


def _tests_only_reverse_closure(
    reverse: dict[str, set[str]], seeds: list[str] | tuple[str, ...]
) -> set[str]:
    """Propagate reverse dependencies strictly within `tests/` (never crossing product docstrings)."""
    visited: set[str] = set(seeds)
    queue: deque[str] = deque(seeds)
    while queue:
        current = queue.popleft()
        for dep in reverse.get(current, ()):
            if dep.startswith("tests/") and dep not in visited:
                visited.add(dep)
                queue.append(dep)
    return visited


def _prepare_runtime_context(
    *,
    runtime_map: dict | None,
    runtime_map_path: Path | None,
    drifted_files: tuple[str, ...] | list[str] | set[str] | None,
    ast_verified_drifted_files: tuple[str, ...] | list[str] | set[str] | None,
    ast_exact_drifted_files: tuple[str, ...] | list[str] | set[str] | None,
    pr_changed_paths: frozenset[str],
    expected_base_sha: str | None,
    require_verified_fetch: bool,
    discovered_set: set[str],
    repo_root: Path,
    reverse: dict[str, set[str]],
) -> tuple[_RuntimeMapContext | None, str | None]:
    raw_payload: object = runtime_map
    if raw_payload is None:
        if runtime_map_path is None:
            return None, None
        try:
            raw_payload = json.loads(runtime_map_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return None, f"runtime map unreadable ({type(exc).__name__})"

    validated, err = validate_runtime_map_payload(raw_payload)
    if validated is None:
        return None, f"invalid runtime map ({err})"

    fetch_ctx = validated.get("fetch_context")
    if require_verified_fetch:
        if not isinstance(fetch_ctx, dict) or fetch_ctx.get("verified") is not True:
            return None, "runtime map missing verified fetch_context"
        if not is_hex_sha40(expected_base_sha):
            return None, "unable to verify PR base SHA against runtime map"
        if fetch_ctx.get("effective_base_sha") != expected_base_sha:
            return None, "runtime map base SHA does not match PR checkout base"

    effective_drifted: tuple[str, ...]
    if drifted_files is not None:
        raw_drifted = list(drifted_files)
    elif isinstance(fetch_ctx, dict) and "drifted_files" in fetch_ctx:
        raw_drifted = fetch_ctx["drifted_files"]
        if not isinstance(raw_drifted, list):
            return None, "runtime map fetch_context.drifted_files must be a list"
    else:
        raw_drifted = []

    cleaned_drifted: list[str] = []
    for entry in raw_drifted:
        if not isinstance(entry, str) or not well_formed(entry):
            return None, f"invalid drifted file path {entry!r}"
        cleaned_drifted.append(entry)
    effective_drifted = tuple(sorted(set(cleaned_drifted)))
    drifted_set = frozenset(effective_drifted)

    raw_ast_verified: object
    if ast_verified_drifted_files is not None:
        raw_ast_verified = list(ast_verified_drifted_files)
    elif drifted_files is None and isinstance(fetch_ctx, dict) and "ast_verified_drifted_files" in fetch_ctx:
        raw_ast_verified = fetch_ctx["ast_verified_drifted_files"]
        if not isinstance(raw_ast_verified, list):
            return None, "runtime map fetch_context.ast_verified_drifted_files must be a list"
    else:
        raw_ast_verified = []

    raw_ast_exact: object
    if ast_exact_drifted_files is not None:
        raw_ast_exact = list(ast_exact_drifted_files)
    elif drifted_files is None and isinstance(fetch_ctx, dict) and "ast_exact_drifted_files" in fetch_ctx:
        raw_ast_exact = fetch_ctx["ast_exact_drifted_files"]
        if not isinstance(raw_ast_exact, list):
            return None, "runtime map fetch_context.ast_exact_drifted_files must be a list"
    else:
        raw_ast_exact = []

    if (
        require_verified_fetch
        and drifted_files is None
        and ast_verified_drifted_files is None
        and ast_exact_drifted_files is None
        and (raw_ast_verified or raw_ast_exact)
    ):
        guard_ver = fetch_ctx.get("ast_drift_guard_version") if isinstance(fetch_ctx, dict) else None
        if isinstance(guard_ver, bool) or guard_ver != AST_DRIFT_GUARD_VERSION:
            return None, f"unsupported ast_drift_guard_version={guard_ver!r}"

    prefork_set: frozenset[str] = validated["prefork_baseline_modules"]
    unbounded_set: frozenset[str] = validated["unbounded_modules"] | prefork_set
    module_to_tests: dict[str, tuple[int, ...]] = validated["module_to_tests"]

    ast_verified_clean: set[str] = set()
    for entry in raw_ast_verified:
        if not isinstance(entry, str) or not well_formed(entry):
            return None, f"invalid ast_verified_drifted_files path {entry!r}"
        if entry not in drifted_set:
            return None, f"ast_verified_drifted_files entry not in drifted_files ({entry})"
        if not is_ast_drift_verifiable_product_module(entry, prefork_baseline=prefork_set):
            return None, f"non-exempt path in ast_verified_drifted_files ({entry})"
        if entry in unbounded_set or entry not in module_to_tests:
            return None, f"unbounded/unobserved path in ast_verified_drifted_files ({entry})"
        if entry not in pr_changed_paths:
            ast_verified_clean.add(entry)
    ast_verified_set = frozenset(ast_verified_clean)

    ast_exact_clean: set[str] = set()
    for entry in raw_ast_exact:
        if not isinstance(entry, str) or not well_formed(entry):
            return None, f"invalid ast_exact_drifted_files path {entry!r}"
        if entry not in drifted_set:
            return None, f"ast_exact_drifted_files entry not in drifted_files ({entry})"
        if not is_ast_drift_verifiable_product_module(entry, prefork_baseline=prefork_set):
            return None, f"non-exempt path in ast_exact_drifted_files ({entry})"
        if entry not in pr_changed_paths:
            ast_exact_clean.add(entry)
    ast_exact_set = frozenset(ast_exact_clean)

    exempt_global_set = ast_verified_set | ast_exact_set
    for path in effective_drifted:
        if is_runtime_map_global_invalidator(path, unbounded_set) and path not in exempt_global_set:
            return None, f"global invalidator drifted on master ({path})"

    measured_files: tuple[str, ...] = validated["measured_test_files"]
    measured_set = frozenset(measured_files)
    if not (measured_set & discovered_set):
        return None, "runtime map measured_test_files has zero overlap with repository tests"

    drifted_test_paths = {p for p in effective_drifted if is_unit_test_path(p)}
    base_untrusted_tests = (discovered_set - measured_set) | drifted_test_paths
    # Propagate drift/unmeasured status through test-to-test reverse edges so
    # unchanged tests importing helpers from a drifted/unmeasured test file are
    # also evaluated via static AST closure (and fail closed if > cap).
    unmeasured_tests = _tests_only_reverse_closure(reverse, sorted(base_untrusted_tests)) & discovered_set
    if len(unmeasured_tests) > MAX_UNMEASURED_TESTS:
        return (
            None,
            f"{len(unmeasured_tests)} unmeasured/drifted unit tests (> {MAX_UNMEASURED_TESTS})",
        )

    # Retain all behavior-changed drifted non-test .py files (excluding only
    # comment/formatting-only `ast_exact_set` whose normalized AST is identical)
    # and propagate reachability invalidation through their transitive consumers.
    drifted_non_test_py = frozenset(
        p
        for p in effective_drifted
        if p.endswith(".py")
        and not is_unit_test_path(p)
        and p not in ast_exact_set
        and (repo_root / p).is_file()
    )
    if drifted_non_test_py:
        drifted_consumer_closure = _reverse_closure(reverse, sorted(drifted_non_test_py))
        reachability_drifted_non_test = frozenset(
            p for p in drifted_consumer_closure if not p.startswith("tests/")
        )
        reachability_drifted_tests = frozenset(drifted_consumer_closure & discovered_set)
    else:
        reachability_drifted_non_test = frozenset()
        reachability_drifted_tests = frozenset()

    # For bounded global invalidators exempted via AST dependency-signature
    # equality (`ast_verified_set`), conservatively union their complete recorded
    # runtime test sets so even runtime-only consumers (computed dynamic imports
    # or shared-state observers) are always covered.
    ast_verified_bounded_tests: set[str] = set()
    for path in ast_verified_set:
        if path in ast_exact_set:
            continue
        for idx in module_to_tests[path]:
            test_path = measured_files[idx]
            if test_path in discovered_set:
                ast_verified_bounded_tests.add(test_path)

    return (
        _RuntimeMapContext(
            source_commit=validated["source_commit"],
            max_tests_per_module=validated["max_tests_per_module"],
            measured_test_files=measured_files,
            measured_set=measured_set,
            unbounded_set=unbounded_set,
            module_to_tests=module_to_tests,
            drifted_set=drifted_set,
            drifted_non_test_py=drifted_non_test_py,
            reachability_drifted_non_test=reachability_drifted_non_test,
            reachability_drifted_tests=reachability_drifted_tests,
            ast_verified_bounded_tests=frozenset(ast_verified_bounded_tests),
            unmeasured_tests=frozenset(unmeasured_tests),
        ),
        None,
    )


def is_unit_test_path(path: str) -> bool:
    """Return True if path matches the unit-test discovery pattern."""
    if not well_formed(path):
        return False
    return (
        path.startswith("tests/")
        and not path.startswith("tests/e2e/")
        and path.endswith(".py")
        and PurePosixPath(path).name.startswith("test_")
    )


def _is_sensitive_product_path(path: str) -> bool:
    if path in SENSITIVE_PRODUCT_FILES or path.startswith(SENSITIVE_PRODUCT_PREFIXES):
        return True
    if PurePosixPath(path).name == "__init__.py":
        return True
    return SENSITIVE_PRODUCT_NAME_RE.search(path) is not None


def _module_name_for_path(rel_path: str) -> str:
    pure = PurePosixPath(rel_path)
    parts = pure.with_suffix("").parts
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _package_parts_for_path(rel_path: str) -> tuple[str, ...]:
    pure = PurePosixPath(rel_path)
    if pure.name == "__init__.py":
        return pure.parent.parts
    return pure.parent.parts


def _resolve_relative_module(rel_path: str, module: str | None, level: int) -> str | None:
    if level <= 0:
        return module
    pkg_parts = _package_parts_for_path(rel_path)
    up = level - 1
    if up > len(pkg_parts):
        return None
    base_parts = pkg_parts[: len(pkg_parts) - up] if up else pkg_parts
    if module:
        return ".".join((*base_parts, *module.split(".")))
    return ".".join(base_parts)


def _is_ios_contract_test_text(rel_path: str, text: str) -> bool:
    if PurePosixPath(rel_path).name.startswith("test_ios_"):
        return True
    if _IOS_REF_PATH_RE.search(text) or _IOS_REF_JOIN_RE.search(text) or _IOS_REF_IMPORT_RE.search(text):
        return True
    return any(token in text for token in _IOS_ARTIFACT_TOKENS)


def select_ios_contract_tests(repo_root: Path, discovered: list[str]) -> set[str]:
    """Select every discovered Python unit test that inspects `ios/` or its artifacts."""
    selected: set[str] = set()
    for rel in discovered:
        path = repo_root / rel
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if _is_ios_contract_test_text(rel, text):
            selected.add(rel)
    if "tests/test_ci_scope.py" in discovered:
        selected.add("tests/test_ci_scope.py")
    return selected


def _scenario_cited_test_files(repo_root: Path) -> set[str]:
    scenarios_dir = repo_root / "tests" / "scenarios"
    if not scenarios_dir.is_dir():
        return set()
    cited: set[str] = set()
    for catalog in sorted(scenarios_dir.glob("*/catalog.yaml")):
        try:
            text = catalog.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for match in _SCENARIO_TEST_CITE_RE.findall(text):
            if not match.startswith("tests/e2e/"):
                cited.add(match)
    return cited


def _scenario_cited_ui_files(repo_root: Path) -> set[str]:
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
        for match in _SCENARIO_UI_CITE_RE.findall(text):
            cited.add(match)
    return cited


def is_eligible_ui_path(path: str) -> bool:
    """Return True if a `ui/` path is eligible for sound Python TIA narrowing."""
    if not well_formed(path) or not path.startswith(ELIGIBLE_UI_PREFIXES):
        return False
    if path.endswith(".py"):
        return False
    if path in PROTECTED_UI_FILES or path.startswith(PROTECTED_UI_PREFIXES):
        return False
    return True


def _ast_static_str(node: ast.AST) -> tuple[str | None, bool]:
    """Return `(text, is_complete)` for a string Constant or JoinedStr static prefix."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value, True
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                return "".join(parts), False
        return "".join(parts), True
    return None, False


def _file_parents_depth(expr: ast.AST) -> int | None:
    """Return how many parent hops above `__file__` `expr` climbs, or None if unrelated.

    Recognizes `Path(__file__).parent...`, `Path(__file__).resolve().parents[N]`,
    and `os.path.dirname(...)` chains in O(depth) time without walking subtrees.
    """
    if isinstance(expr, ast.Name) and expr.id == "__file__":
        return -1
    if isinstance(expr, ast.Subscript):
        if isinstance(expr.value, ast.Attribute) and expr.value.attr == "parents":
            base_depth = _file_parents_depth(expr.value.value)
            if base_depth is not None and isinstance(expr.slice, ast.Constant) and isinstance(expr.slice.value, int):
                return max(0, base_depth) + expr.slice.value + 1
        return None
    if isinstance(expr, ast.Attribute):
        if expr.attr == "parent":
            base_depth = _file_parents_depth(expr.value)
            if base_depth is not None:
                return max(0, base_depth) + 1
        return None
    if isinstance(expr, ast.Call):
        if isinstance(expr.func, ast.Attribute) and expr.func.attr in ("resolve", "absolute"):
            return _file_parents_depth(expr.func.value)
        fn = (
            expr.func.id
            if isinstance(expr.func, ast.Name)
            else (expr.func.attr if isinstance(expr.func, ast.Attribute) else "")
        )
        if fn in ("Path", "PurePath", "PurePosixPath") and len(expr.args) == 1:
            base_depth = _file_parents_depth(expr.args[0])
            if base_depth is not None:
                return max(0, base_depth)
        if fn == "dirname" and len(expr.args) == 1:
            base_depth = _file_parents_depth(expr.args[0])
            if base_depth is not None:
                return max(0, base_depth) + 1
        if fn in ("abspath", "realpath") and len(expr.args) == 1:
            return _file_parents_depth(expr.args[0])
    return None


def _expr_is_repo_root(
    expr: ast.AST,
    repo_root_names: set[str],
    *,
    expected_depth: int | None = None,
) -> bool:
    """Return True if an AST expression statically references the repository root."""
    if isinstance(expr, ast.Name):
        return expr.id in repo_root_names or expr.id in _REPO_ROOT_CONVENTION_NAMES
    if isinstance(expr, ast.Call):
        fn = (
            expr.func.id
            if isinstance(expr.func, ast.Name)
            else (expr.func.attr if isinstance(expr.func, ast.Attribute) else "")
        )
        if fn == "cwd" and isinstance(expr.func, ast.Attribute):
            return True
        if fn == "str" and len(expr.args) == 1:
            return _expr_is_repo_root(expr.args[0], repo_root_names, expected_depth=expected_depth)
        if fn in ("Path", "PurePath", "PurePosixPath"):
            if not expr.args:
                return True
            if isinstance(expr.args[0], ast.Constant) and expr.args[0].value in (".", ""):
                return True
    depth = _file_parents_depth(expr)
    if depth is None:
        return False
    if expected_depth is None:
        return depth >= 1
    return depth == expected_depth


def _extract_literal_strings(expr: ast.AST) -> list[str]:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return [expr.value]
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        return [
            elt.value
            for elt in expr.elts
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
        ]
    return []


def _is_main_guard(stmt: ast.AST) -> bool:
    """Return True if `stmt` is `if __name__ == '__main__':` (never runs on import)."""
    if not isinstance(stmt, ast.If) or not isinstance(stmt.test, ast.Compare):
        return False
    if len(stmt.test.ops) != 1 or not isinstance(stmt.test.ops[0], ast.Eq) or len(stmt.test.comparators) != 1:
        return False
    left, right = stmt.test.left, stmt.test.comparators[0]
    return (
        (isinstance(left, ast.Name) and left.id == "__name__" and isinstance(right, ast.Constant) and right.value == "__main__")
        or (isinstance(right, ast.Name) and right.id == "__name__" and isinstance(left, ast.Constant) and left.value == "__main__")
    )


def _collect_string_bindings(nodes: list[ast.AST]) -> dict[str, set[str]]:
    """Collect literal string bindings from assignments, `for` loops, and comprehensions."""
    bindings: dict[str, set[str]] = {}
    for node in nodes:
        if isinstance(node, ast.Assign):
            vals = _extract_literal_strings(node.value)
            if vals:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        bindings.setdefault(target.id, set()).update(vals)
        elif isinstance(node, ast.For) and isinstance(node.target, ast.Name):
            vals = _extract_literal_strings(node.iter)
            if vals:
                bindings.setdefault(node.target.id, set()).update(vals)
        elif isinstance(node, ast.comprehension) and isinstance(node.target, ast.Name):
            vals = _extract_literal_strings(node.iter)
            if vals:
                bindings.setdefault(node.target.id, set()).update(vals)
    return bindings


def _normalize_ui_ref(repo_root: Path, raw: str, complete: bool) -> tuple[str, bool] | None:
    """Normalize a raw `ui` reference into `(path_or_prefix, is_prefix)`."""
    cleaned = raw.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned in ("ui", "ui/"):
        return ("ui/", True)
    if not cleaned.startswith("ui/"):
        return None
    wild = _UI_REF_WILDCARD_RE.search(cleaned)
    if wild is not None:
        cleaned = cleaned[: wild.start()]
        complete = False
    trimmed = cleaned.rstrip("/")
    if not trimmed or trimmed == "ui":
        return ("ui/", True)
    parts = [part for part in trimmed.split("/") if part and part != "."]
    if ".." in parts:
        return ("ui/", True)
    norm = "/".join(parts)
    if not complete:
        if cleaned.endswith("/") or "." not in parts[-1]:
            return (f"{norm}/", True)
        parent = "/".join(parts[:-1])
        return (f"{parent}/" if parent else "ui/", True)
    if (repo_root / norm).is_dir() or cleaned.endswith("/") or "." not in parts[-1]:
        return (f"{norm}/", True)
    return (norm, False)


_NON_UI_GLOB_PREFIXES = (
    "core/",
    "modules/",
    "vibe/",
    "storage/",
    "config/",
    "tests/",
    "ios/",
    "desktop/",
    "scripts/",
    "skills/",
    "docs/",
    "assets/",
    "packaging/",
    "patches/",
    "npm/",
    ".github/",
)
_UI_SOURCE_SCAN_MARKERS = (b"ui", b"ls-files", b"rglob", b"glob", b"walk")


def _glob_pattern_can_hit_ui(arg: ast.AST | None, str_bindings: dict[str, set[str]]) -> bool:
    """Return True if a `ROOT.glob(pattern)` / `ROOT.rglob(pattern)` pattern could touch `ui/`."""
    if arg is None:
        return True
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        pat = arg.value.replace("\\", "/").lstrip("./")
        if pat.endswith(".py") or pat.startswith(_NON_UI_GLOB_PREFIXES):
            return False
        return True
    if isinstance(arg, ast.Name) and arg.id in str_bindings:
        vals = str_bindings[arg.id]
        if vals and all(
            v.replace("\\", "/").lstrip("./").endswith(".py")
            or v.replace("\\", "/").lstrip("./").startswith(_NON_UI_GLOB_PREFIXES)
            for v in vals
        ):
            return False
    return True


def _collect_symbol_ui_refs(
    repo_root: Path,
    nodes: list[ast.AST],
    *,
    rel_path: str,
    skip_embedded: bool,
    docstrings: set[int],
    repo_root_names: set[str],
    module_str_bindings: dict[str, set[str]],
) -> tuple[set[str], set[str], bool]:
    """Extract `(exact_files, dir_prefixes, has_param_ui_root_scan)` for one symbol."""
    expected_depth = len(PurePosixPath(rel_path).parts)
    exact: set[str] = set()
    prefixes: set[str] = set()
    has_param_ui_root_scan = False
    str_bindings = {k: set(v) for k, v in module_str_bindings.items()}
    for k, v in _collect_string_bindings(nodes).items():
        str_bindings.setdefault(k, set()).update(v)

    def _record(raw: str, complete: bool) -> None:
        normalized = _normalize_ui_ref(repo_root, raw, complete)
        if normalized is None:
            return
        norm, is_prefix = normalized
        if is_prefix:
            prefixes.add(norm)
        else:
            exact.add(norm)

    div_children: set[int] = {
        id(node.left)
        for node in nodes
        if isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Div)
        and isinstance(node.left, ast.BinOp)
        and isinstance(node.left.op, ast.Div)
    }

    for node in nodes:
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and id(node) not in div_children:
            chain: list[ast.AST] = []
            cur: ast.AST = node
            while isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Div):
                chain.append(cur.right)
                cur = cur.left
            chain.append(cur)
            chain.reverse()
            # Handle `ROOT / var` where `var` iterates/binds `"ui"` or `"ui/..."`.
            if len(chain) >= 2 and _expr_is_repo_root(chain[0], repo_root_names):
                seg1 = chain[1]
                if isinstance(seg1, ast.Name) and seg1.id in str_bindings:
                    for bound in str_bindings[seg1.id]:
                        cleaned_b = bound.replace("\\", "/").strip("/")
                        if cleaned_b == "ui" or cleaned_b.startswith("ui/"):
                            _record(cleaned_b, len(chain) == 2)
            for idx, seg in enumerate(chain):
                text, complete = _ast_static_str(seg)
                if text is None:
                    continue
                cleaned = text.replace("\\", "/").strip("/")
                if cleaned == "ui" or cleaned.startswith("ui/"):
                    parts = [cleaned]
                    full_complete = complete
                    if complete:
                        for nxt in chain[idx + 1 :]:
                            nt, nc = _ast_static_str(nxt)
                            if nt is None:
                                full_complete = False
                                break
                            parts.append(nt.replace("\\", "/").lstrip("/"))
                            if not nc:
                                full_complete = False
                                break
                    joined = "/".join(p for p in parts if p)
                    if joined == "ui" and idx > 0 and not _expr_is_repo_root(chain[0], repo_root_names):
                        has_param_ui_root_scan = True
                        break
                    _record(joined, full_complete)
                    break

        elif isinstance(node, ast.Call):
            fn = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
            )
            if fn in _PATH_CTOR_NAMES:
                if (
                    len(node.args) >= 2
                    and _expr_is_repo_root(node.args[0], repo_root_names)
                    and isinstance(node.args[1], ast.Name)
                    and node.args[1].id in str_bindings
                ):
                    for bound in str_bindings[node.args[1].id]:
                        cleaned_b = bound.replace("\\", "/").strip("/")
                        if cleaned_b == "ui" or cleaned_b.startswith("ui/"):
                            _record(cleaned_b, len(node.args) == 2)
                for idx, arg in enumerate(node.args):
                    text, complete = _ast_static_str(arg)
                    if text is None:
                        continue
                    cleaned = text.replace("\\", "/").strip("/")
                    if cleaned == "ui" or cleaned.startswith("ui/"):
                        parts = [cleaned]
                        full_complete = complete
                        if complete:
                            for nxt in node.args[idx + 1 :]:
                                nt, nc = _ast_static_str(nxt)
                                if nt is None:
                                    full_complete = False
                                    break
                                parts.append(nt.replace("\\", "/").lstrip("/"))
                                if not nc:
                                    full_complete = False
                                    break
                        joined = "/".join(p for p in parts if p)
                        if joined == "ui" and idx > 0 and not _expr_is_repo_root(node.args[0], repo_root_names):
                            has_param_ui_root_scan = True
                            break
                        _record(joined, full_complete)
                        break

            # Detect broad `ROOT.rglob(...)` / `os.walk(ROOT)` not restricted to `*.py` or non-`ui/` roots.
            if fn in ("rglob", "glob") and isinstance(node.func, ast.Attribute):
                if _expr_is_repo_root(node.func.value, repo_root_names, expected_depth=expected_depth):
                    pattern_arg = node.args[0] if node.args else None
                    if _glob_pattern_can_hit_ui(pattern_arg, str_bindings):
                        prefixes.add("ui/")
            elif fn == "walk" and node.args and _expr_is_repo_root(
                node.args[0], repo_root_names, expected_depth=expected_depth
            ):
                prefixes.add("ui/")

            # Detect broad `git ls-files` scans not restricted to `*.py` or `--error-unmatch`.
            str_args: list[str] = []
            for arg in node.args:
                if isinstance(arg, (ast.List, ast.Tuple)):
                    str_args.extend(
                        elt.value
                        for elt in arg.elts
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    )
                elif isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    str_args.append(arg.value)
            if (
                "git" in str_args
                and "ls-files" in str_args
                and not any(s.endswith(".py") for s in str_args)
                and "--error-unmatch" not in str_args
            ):
                cwd_kw = next((kw.value for kw in node.keywords if kw.arg == "cwd"), None)
                if fn in _SUBPROCESS_CALL_NAMES:
                    if cwd_kw is None or _expr_is_repo_root(cwd_kw, repo_root_names):
                        prefixes.add("ui/")
                    else:
                        has_param_ui_root_scan = True
                else:
                    if cwd_kw is not None and _expr_is_repo_root(cwd_kw, repo_root_names):
                        prefixes.add("ui/")
                    elif any(_expr_is_repo_root(a, repo_root_names) for a in node.args[1:]):
                        prefixes.add("ui/")
                    else:
                        has_param_ui_root_scan = True

        if not skip_embedded:
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstrings
                and "\n" not in node.value
            ):
                for match in _UI_EMBEDDED_PATH_RE.finditer(node.value):
                    _record(match.group(1), True)
            elif isinstance(node, ast.JoinedStr):
                text, complete = _ast_static_str(node)
                if text and "\n" not in text:
                    for match in _UI_EMBEDDED_PATH_RE.finditer(text):
                        _record(match.group(1), complete)

    return exact, prefixes, has_param_ui_root_scan


def select_ui_contract_tests(
    repo_root: Path,
    changed_ui_paths: list[str] | tuple[str, ...],
    discovered: list[str],
) -> set[str]:
    """Dynamically discover all Python unit tests that can be affected by `changed_ui_paths`.

    Performs a symbol-level AST + path-literal scan across all repository Python
    files (`tests/`, `core/`, `modules/`, `vibe/`, `storage/`, `config/`, `ios/`,
    `scripts/`, `main.py`) and propagates transitively through imports, helper
    calls, and test script references. Raises `SyntaxError` / `OSError` on
    unparseable/unreadable repository Python files so callers fail closed.
    """
    discovered_set = set(discovered)
    py_files = _collect_repo_python_files(repo_root)
    all_targets = set(py_files)
    module_to_file: dict[str, str] = {}
    for rel in sorted(all_targets):
        mod = _module_name_for_path(rel)
        if mod:
            module_to_file[mod] = rel

    def _resolve_mod(mod: str) -> list[str]:
        resolved: list[str] = []
        parts = mod.split(".")
        for length in range(len(parts), 0, -1):
            target = module_to_file.get(".".join(parts[:length]))
            if target is not None:
                resolved.append(target)
        return resolved

    sym_rev: dict[tuple[str, str], set[tuple[str, str]]] = {}
    repo_root_call_rev: dict[tuple[str, str], set[tuple[str, str]]] = {}
    file_symbols: dict[str, set[str]] = {}
    sym_ui_refs: dict[tuple[str, str], tuple[set[str], set[str]]] = {}
    param_ui_root_syms: set[tuple[str, str]] = set()

    def _add_edge(src_node: tuple[str, str], dep_node: tuple[str, str]) -> None:
        if src_node != dep_node:
            sym_rev.setdefault(src_node, set()).add(dep_node)

    def _add_root_call(src_node: tuple[str, str], dep_node: tuple[str, str]) -> None:
        if src_node != dep_node:
            repo_root_call_rev.setdefault(src_node, set()).add(dep_node)

    for rel in py_files:
        source = (repo_root / rel).read_bytes()
        tree = ast.parse(source, filename=rel)
        expected_depth = len(PurePosixPath(rel).parts)
        has_ui_scan_marker = any(marker in source for marker in _UI_SOURCE_SCAN_MARKERS)

        top_defs: dict[str, list[ast.AST]] = {"<module>": []}
        defined_names: set[str] = set()
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                defined_names.add(stmt.name)
                top_defs.setdefault(stmt.name, []).append(stmt)
            elif _is_main_guard(stmt):
                # `if __name__ == "__main__":` never runs on import; keep it isolated from `<module>`.
                top_defs.setdefault("<__main__>", []).append(stmt)
            else:
                top_defs["<module>"].append(stmt)

        # Single AST walk per symbol, reused across docstring, repo-root, UI-ref, and import analysis.
        sym_nodes: dict[str, list[ast.AST]] = {
            sym_name: list(ast.walk(ast.Module(body=stmts, type_ignores=[])))
            for sym_name, stmts in top_defs.items()
        }
        for node in sym_nodes["<module>"]:
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                defined_names.add(node.id)
        file_symbols[rel] = set(top_defs.keys()) | defined_names
        for name in defined_names:
            _add_edge((rel, "<module>"), (rel, name))

        docstrings: set[int] = set()
        if (
            tree.body
            and isinstance(tree.body[0], ast.Expr)
            and isinstance(tree.body[0].value, ast.Constant)
            and isinstance(tree.body[0].value.value, str)
        ):
            docstrings.add(id(tree.body[0].value))

        assigns: list[tuple[list[str], ast.AST]] = []
        check_root_assigns = (
            b"__file__" in source or b".cwd(" in source or b"Path(" in source or b"ROOT" in source
        )
        for nodes in sym_nodes.values():
            for node in nodes:
                if (
                    isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.body
                    and isinstance(node.body[0], ast.Expr)
                    and isinstance(node.body[0].value, ast.Constant)
                    and isinstance(node.body[0].value.value, str)
                ):
                    docstrings.add(id(node.body[0].value))
                if check_root_assigns:
                    if isinstance(node, ast.Assign):
                        targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
                        if targets:
                            assigns.append((targets, node.value))
                    elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                        assigns.append(([node.target.id], node.value))
        repo_root_names: set[str] = set()
        if assigns:
            changed = True
            while changed:
                changed = False
                for targets, value in assigns:
                    if _expr_is_repo_root(value, repo_root_names, expected_depth=expected_depth):
                        for target in targets:
                            if target not in repo_root_names:
                                repo_root_names.add(target)
                                changed = True

        module_str_bindings = _collect_string_bindings(sym_nodes["<module>"]) if has_ui_scan_marker else {}

        mod_level_aliases: dict[str, str] = {}
        mod_level_sym_imports: dict[str, tuple[str, str]] = {}
        for stmt in sym_nodes["<module>"]:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    tf = module_to_file.get(alias.name)
                    if tf is not None:
                        mod_level_aliases[alias.asname or alias.name] = tf
            elif isinstance(stmt, ast.ImportFrom):
                base_mod = _resolve_relative_module(rel, stmt.module, stmt.level)
                if base_mod:
                    resolved_base = _resolve_mod(base_mod)
                    for alias in stmt.names:
                        if alias.name == "*":
                            continue
                        sub_tf = module_to_file.get(f"{base_mod}.{alias.name}")
                        if sub_tf is not None:
                            mod_level_aliases[alias.asname or alias.name] = sub_tf
                        elif resolved_base:
                            mod_level_sym_imports[alias.asname or alias.name] = (resolved_base[0], alias.name)

        skip_ui = rel == "scripts/ci_python_tia.py" or not has_ui_scan_marker
        skip_embedded = rel.startswith("scripts/")

        for sym_name, nodes in sym_nodes.items():
            cur_node = (rel, sym_name)
            if not skip_ui:
                exact, prefixes, has_param_scan = _collect_symbol_ui_refs(
                    repo_root,
                    nodes,
                    rel_path=rel,
                    skip_embedded=skip_embedded,
                    docstrings=docstrings,
                    repo_root_names=repo_root_names,
                    module_str_bindings=module_str_bindings,
                )
                if exact or prefixes:
                    sym_ui_refs[cur_node] = (exact, prefixes)
                if has_param_scan:
                    param_ui_root_syms.add(cur_node)

            local_aliases = dict(mod_level_aliases)
            local_sym_imports = dict(mod_level_sym_imports)
            for node in nodes:
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        tf = module_to_file.get(alias.name)
                        for rtf in _resolve_mod(alias.name):
                            _add_edge((rtf, "<module>"), cur_node)
                        if tf is not None:
                            local_aliases[alias.asname or alias.name] = tf
                elif isinstance(node, ast.ImportFrom):
                    base_mod = _resolve_relative_module(rel, node.module, node.level)
                    if base_mod:
                        resolved_base = _resolve_mod(base_mod)
                        for alias in node.names:
                            if alias.name == "*":
                                for tf in resolved_base:
                                    _add_edge((tf, "<any>"), cur_node)
                            else:
                                sub_tf = module_to_file.get(f"{base_mod}.{alias.name}")
                                if sub_tf is not None:
                                    for rtf in _resolve_mod(f"{base_mod}.{alias.name}"):
                                        _add_edge((rtf, "<module>"), cur_node)
                                    local_aliases[alias.asname or alias.name] = sub_tf
                                else:
                                    for tf in resolved_base:
                                        _add_edge((tf, alias.name), cur_node)
                                        _add_edge((tf, "<module>"), cur_node)
                                    if resolved_base:
                                        local_sym_imports[alias.asname or alias.name] = (
                                            resolved_base[0],
                                            alias.name,
                                        )

            # Track `alias.attr` Name nodes so bare module alias uses (e.g. `getattr(mod, ...)`)
            # fall back conservatively to `<any>` without building a full parent_map.
            attr_name_ids: set[int] = set()
            if local_aliases:
                for node in nodes:
                    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                        if node.value.id in local_aliases:
                            tf = local_aliases[node.value.id]
                            _add_edge((tf, node.attr), cur_node)
                            _add_edge((tf, "<module>"), cur_node)
                            attr_name_ids.add(id(node.value))

            for node in nodes:
                if isinstance(node, ast.Name):
                    if node.id in top_defs and node.id != sym_name:
                        _add_edge((rel, node.id), cur_node)
                    if local_aliases and node.id in local_aliases and id(node) not in attr_name_ids:
                        if isinstance(node.ctx, ast.Load):
                            _add_edge((local_aliases[node.id], "<any>"), cur_node)
                elif isinstance(node, ast.Attribute) and local_aliases:
                    if not isinstance(node.value, ast.Name):
                        parts: list[str] = []
                        cur_expr: ast.AST = node
                        while isinstance(cur_expr, ast.Attribute):
                            parts.append(cur_expr.attr)
                            cur_expr = cur_expr.value
                        if isinstance(cur_expr, ast.Name):
                            parts.append(cur_expr.id)
                            parts.reverse()
                            dotted_mod = ".".join(parts[:-1])
                            if dotted_mod in local_aliases:
                                tf = local_aliases[dotted_mod]
                                _add_edge((tf, parts[-1]), cur_node)
                                _add_edge((tf, "<module>"), cur_node)
                elif isinstance(node, ast.Call):
                    if node.args or node.keywords:
                        has_root_arg = any(
                            _expr_is_repo_root(arg, repo_root_names, expected_depth=expected_depth)
                            for arg in (*node.args, *(kw.value for kw in node.keywords))
                        )
                        if has_root_arg:
                            callee = node.func
                            if isinstance(callee, ast.Name):
                                if callee.id in top_defs:
                                    _add_root_call((rel, callee.id), cur_node)
                                if callee.id in local_sym_imports:
                                    _add_root_call(local_sym_imports[callee.id], cur_node)
                            elif isinstance(callee, ast.Attribute):
                                if isinstance(callee.value, ast.Name) and callee.value.id in local_aliases:
                                    _add_root_call((local_aliases[callee.value.id], callee.attr), cur_node)
                                elif local_aliases:
                                    c_parts: list[str] = []
                                    c_expr: ast.AST = callee
                                    while isinstance(c_expr, ast.Attribute):
                                        c_parts.append(c_expr.attr)
                                        c_expr = c_expr.value
                                    if isinstance(c_expr, ast.Name):
                                        c_parts.append(c_expr.id)
                                        c_parts.reverse()
                                        dotted_c = ".".join(c_parts[:-1])
                                        if dotted_c in local_aliases:
                                            _add_root_call((local_aliases[dotted_c], c_parts[-1]), cur_node)
                elif (
                    rel.startswith("tests/")
                    and isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and id(node) not in docstrings
                ):
                    txt = node.value
                    if ".py" in txt:
                        if txt in all_targets:
                            _add_edge((txt, "<any>"), cur_node)
                        else:
                            for cand in _REPO_PY_PATH_RE.findall(txt):
                                if cand in all_targets:
                                    _add_edge((cand, "<any>"), cur_node)
                    if "." in txt:
                        for dotted in _REPO_DOTTED_MOD_RE.findall(txt):
                            for tf in _resolve_mod(dotted):
                                _add_edge((tf, "<any>"), cur_node)

    for rel, syms in file_symbols.items():
        is_unit = rel in discovered_set
        for sym in syms:
            if is_unit and sym.startswith("test_"):
                continue
            _add_edge((rel, sym), (rel, "<any>"))

    # Propagate parameterized `repo_root / "ui"` helpers to callers passing repo-root expressions.
    param_closure: set[tuple[str, str]] = set(param_ui_root_syms)
    param_queue: deque[tuple[str, str]] = deque(sorted(param_ui_root_syms))
    activated_param_callers: set[tuple[str, str]] = set()
    while param_queue:
        cur = param_queue.popleft()
        for caller in repo_root_call_rev.get(cur, ()):
            activated_param_callers.add(caller)
        for dep in sym_rev.get(cur, ()):
            # Stay inside named helper functions (never `test_*` or broad `<any>`) until a caller passes repo root.
            if not (dep[0] in discovered_set and dep[1].startswith("test_")) and dep[1] != "<any>" and dep not in param_closure:
                param_closure.add(dep)
                param_queue.append(dep)

    seeds: set[tuple[str, str]] = set(activated_param_callers)
    for node_key, (exact, prefixes) in sym_ui_refs.items():
        for ui_path in changed_ui_paths:
            if ui_path in exact or any(ui_path.startswith(pref) for pref in prefixes):
                seeds.add(node_key)
                break

    visited: set[tuple[str, str]] = set(seeds)
    queue: deque[tuple[str, str]] = deque(sorted(seeds))
    while queue:
        cur = queue.popleft()
        for nxt in sym_rev.get(cur, ()):
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)

    return {rel for rel, _ in visited if rel in discovered_set}


def _collect_repo_python_files(repo_root: Path) -> list[str]:
    files: list[str] = []
    main_py = repo_root / "main.py"
    if main_py.is_file() and not main_py.is_symlink():
        files.append("main.py")
    for top in PYTHON_GRAPH_ROOTS:
        base = repo_root / top
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(repo_root).as_posix()
            if "tests/e2e/" in rel or "/__pycache__/" in rel:
                continue
            files.append(rel)
    return sorted(set(files))


_READONLY_SYS_MODULES_METHODS = frozenset({"get", "values", "keys", "items"})
_EPHEMERAL_LOADER_NAMES = frozenset({
    "spec_from_file_location",
    "run_path",
    "run_module",
})
_SUBPROCESS_EXEC_NAMES = frozenset({
    "Popen",
    "create_subprocess_exec",
    "create_subprocess_shell",
    "execl",
    "execle",
    "execlp",
    "execlpe",
    "execv",
    "execve",
    "execvp",
    "execvpe",
    "spawnl",
    "spawnle",
    "spawnlp",
    "spawnlpe",
    "spawnv",
    "spawnve",
    "spawnvp",
    "spawnvpe",
})
_TELEMETRY_BYPASS_FLAGS = frozenset({"-I", "-S", "-E"})
_TELEMETRY_BYPASS_SHELL_FLAG_RE = re.compile(r"(?:^|\s)-[ISE](?:\s|$)")
_TELEMETRY_BYPASS_ENV_TOKENS = (
    "PYTHONPATH",
    "PYTHONNOUSERSITE",
    "CI_TEST_METRICS",
    "AVIBE_CI_METRICS",
)


def _is_sys_modules_attr(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "modules"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


def _has_ephemeral_module_loader(tree: ast.AST) -> bool:
    """Return True if AST mutates `sys.modules` or loads modules outside `sys.modules`.

    End-of-file `sys.modules` telemetry can miss imports made inside
    `patch.dict(sys.modules, ...)`, `monkeypatch.setitem/delitem(sys.modules, ...)`,
    `importlib.util.spec_from_file_location`, or `runpy.run_path`/`run_module`.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name == "runpy" for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            if node.module == "runpy":
                return True
            if node.module == "sys" and any(alias.name in {"modules", "*"} for alias in node.names):
                return True
            if any(alias.name in _EPHEMERAL_LOADER_NAMES for alias in node.names):
                return True
        elif isinstance(node, ast.Attribute) and node.attr in _EPHEMERAL_LOADER_NAMES:
            return True
        elif isinstance(node, ast.Name) and node.id in _EPHEMERAL_LOADER_NAMES:
            return True
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Subscript) and _is_sys_modules_attr(target.value):
                    return True
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Subscript) and _is_sys_modules_attr(target.value):
                    return True
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and _is_sys_modules_attr(node.func.value):
                if node.func.attr not in _READONLY_SYS_MODULES_METHODS:
                    return True
            for arg in (*node.args, *(kw.value for kw in node.keywords)):
                if _is_sys_modules_attr(arg):
                    return True
                if isinstance(arg, ast.Constant) and arg.value == "sys.modules":
                    return True
    return False


def _has_subprocess_telemetry_bypass(tree: ast.AST, *, include_custom_env: bool) -> bool:
    """Return True if AST can spawn Python subprocesses bypassing sitecustomize telemetry.

    Child Python telemetry relies on inherited `PYTHONPATH` and collector env vars.
    Tests that pass a custom/stripped `env=...` to subprocesses, use `os.exec*`/`os.spawn*`,
    modify `PYTHONPATH`/`PYTHONNOUSERSITE`/telemetry env vars, or invoke Python with
    `-I`/`-S`/`-E` can execute repo modules unrecorded by the runtime map.
    """
    has_subprocess_api = False
    has_env_kw = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name == "subprocess" for alias in node.names):
                has_subprocess_api = True
        elif isinstance(node, ast.ImportFrom):
            if node.module == "subprocess":
                has_subprocess_api = True
            if any(alias.name in _SUBPROCESS_EXEC_NAMES for alias in node.names):
                has_subprocess_api = True
                if any(alias.name.startswith(("exec", "spawn")) for alias in node.names):
                    return True
        elif isinstance(node, ast.Attribute) and node.attr in _SUBPROCESS_EXEC_NAMES:
            has_subprocess_api = True
            if node.attr.startswith(("exec", "spawn")):
                return True
        elif isinstance(node, ast.Call):
            if any(kw.arg == "env" for kw in node.keywords):
                has_env_kw = True
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
            if text in _TELEMETRY_BYPASS_FLAGS:
                return True
            if any(token in text for token in _TELEMETRY_BYPASS_ENV_TOKENS):
                return True
            if "python" in text.lower() and _TELEMETRY_BYPASS_SHELL_FLAG_RE.search(text):
                return True
    return include_custom_env and has_subprocess_api and has_env_kw


def _analyze_repo_python_graph(
    repo_root: Path,
    *,
    extra_target_files: tuple[str, ...] = (),
) -> tuple[dict[str, set[str]], dict[str, set[str]], frozenset[str]]:
    """Single-pass AST scan returning `(reverse, test_import_reverse, ephemeral_loaders)`.

    Raises `SyntaxError` or `OSError` on unreadable/unparseable repository Python
    files so callers fail closed to the full suite.
    """
    py_files = _collect_repo_python_files(repo_root)
    all_targets = set(py_files) | set(extra_target_files)
    module_to_file: dict[str, str] = {}
    basename_to_non_test_files: dict[str, list[str]] = {}
    for rel in sorted(all_targets):
        mod = _module_name_for_path(rel)
        if mod:
            module_to_file[mod] = rel
        name = PurePosixPath(rel).name
        if not rel.startswith("tests/") and name not in ("__init__.py", "__main__.py"):
            basename_to_non_test_files.setdefault(name, []).append(rel)

    def _resolve_mod(mod: str) -> list[str]:
        resolved: list[str] = []
        parts = mod.split(".")
        # Walk from full module up to top-level package so package __init__.py
        # dependencies are also recorded when present.
        for length in range(len(parts), 0, -1):
            prefix = ".".join(parts[:length])
            target = module_to_file.get(prefix)
            if target is not None:
                resolved.append(target)
        return resolved

    reverse: dict[str, set[str]] = {}
    test_import_reverse: dict[str, set[str]] = {}
    incomplete_telemetry_files: set[str] = set()
    for rel in py_files:
        source = (repo_root / rel).read_bytes()
        tree = ast.parse(source, filename=rel)
        is_test_tree = rel.startswith("tests/")
        if _has_ephemeral_module_loader(tree) or _has_subprocess_telemetry_bypass(
            tree,
            include_custom_env=is_test_tree,
        ):
            incomplete_telemetry_files.add(rel)
        deps: set[str] = set()
        import_deps: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    resolved = _resolve_mod(alias.name)
                    deps.update(resolved)
                    import_deps.update(resolved)
            elif isinstance(node, ast.ImportFrom):
                base_mod = _resolve_relative_module(rel, node.module, node.level)
                if base_mod:
                    resolved_base = _resolve_mod(base_mod)
                    deps.update(resolved_base)
                    import_deps.update(resolved_base)
                    for alias in node.names:
                        if alias.name != "*":
                            resolved_sub = _resolve_mod(f"{base_mod}.{alias.name}")
                            deps.update(resolved_sub)
                            import_deps.update(resolved_sub)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                # CI scripts (scripts/ci_*.py) list repo paths in static routing
                # tables rather than importing/executing them; edits to scripts/
                # always fail closed via ALWAYS_FULL_PREFIXES, and real imports
                # in scripts/ are still tracked above.
                if rel.startswith("scripts/"):
                    continue
                text = node.value
                if ".py" in text:
                    if text in all_targets:
                        deps.add(text)
                    else:
                        for candidate in _REPO_PY_PATH_RE.findall(text):
                            if candidate in all_targets:
                                deps.add(candidate)
                    # Also resolve sibling/relative script filenames (e.g.
                    # Path(__file__).with_name("job_wrapper.py")) and bare
                    # non-test helper script names executed via subprocess.
                    rel_dir = PurePosixPath(rel).parent.as_posix()
                    for token in _PY_TOKEN_RE.findall(text):
                        if rel_dir and rel_dir != ".":
                            sibling = posixpath.normpath(f"{rel_dir}/{token}")
                            if sibling in all_targets:
                                deps.add(sibling)
                        base = PurePosixPath(token).name
                        if base in basename_to_non_test_files:
                            deps.update(basename_to_non_test_files[base])
                if "." in text:
                    for dotted in _REPO_DOTTED_MOD_RE.findall(text):
                        deps.update(_resolve_mod(dotted))
        deps.discard(rel)
        import_deps.discard(rel)
        for target in deps:
            reverse.setdefault(target, set()).add(rel)
        if rel.startswith("tests/"):
            for target in import_deps:
                if target.startswith("tests/"):
                    test_import_reverse.setdefault(target, set()).add(rel)
    return reverse, test_import_reverse, frozenset(incomplete_telemetry_files)


def build_reverse_dependency_graph(
    repo_root: Path,
    *,
    extra_target_files: tuple[str, ...] = (),
) -> dict[str, set[str]]:
    """Build `{target_py: {dependent_py, ...}}` from AST imports and string literals.

    Raises `SyntaxError` or `OSError` on unreadable/unparseable repository Python
    files so callers fail closed to the full suite.
    """
    reverse, _, _ = _analyze_repo_python_graph(repo_root, extra_target_files=extra_target_files)
    return reverse


def _load_planning_weights(repo_root: Path) -> dict[str, float]:
    timings = load_timings(repo_root / DEFAULT_TIMINGS_PATH)
    weights_path = repo_root / DEFAULT_PLANNING_WEIGHTS_PATH
    if not weights_path.is_file():
        legacy = repo_root / "scripts/ci_pr_unit_weights.json"
        if legacy.is_file():
            weights_path = legacy
    return {**timings, **load_timings(weights_path)}


def _estimate_selected_weight(repo_root: Path, selected: list[str]) -> float:
    weights = _load_planning_weights(repo_root)
    ratios = [
        weights[rel] / structural_weight(repo_root / rel)
        for rel in selected
        if rel in weights
    ]
    scale = statistics.median(ratios) if ratios else DEFAULT_UNMEASURED_SCALE
    total = 0.0
    for rel in selected:
        if rel in weights:
            total += float(weights[rel])
        else:
            total += max(1.0, structural_weight(repo_root / rel) * scale)
    return total


def select_unit_tests(
    *,
    mode: str,
    portfolio: bool,
    unit_job_route: str,
    scope: Scope | None,
    repo_root: Path,
    runtime_map: dict | None = None,
    runtime_map_path: Path | None = None,
    drifted_files: tuple[str, ...] | list[str] | set[str] | None = None,
    ast_verified_drifted_files: tuple[str, ...] | list[str] | set[str] | None = None,
    ast_exact_drifted_files: tuple[str, ...] | list[str] | set[str] | None = None,
    expected_base_sha: str | None = None,
    require_verified_fetch: bool = False,
) -> TiaPlan:
    """Compute a sound, fail-closed unit-test selection plan."""
    if mode != "PR":
        return TiaPlan("full", f"mode={mode} always runs full unit suite")
    if not portfolio:
        return TiaPlan("full", "FAST_PR_ENABLED is not active")
    if unit_job_route != "run":
        return TiaPlan("full", "unit-test-shards is not dispatched")
    if scope is None or not scope.routable:
        return TiaPlan("full", "diff classification is not routable")
    paths = scope.verified_paths or scope.paths
    if not paths:
        return TiaPlan("full", "no verified changed paths")
    if scope.platform_reason.startswith("added name "):
        return TiaPlan("full", f"non-portable added filename ({scope.platform_reason})")

    changed_unit_tests: list[str] = []
    deleted_unit_tests: list[str] = []
    changed_product_py: list[str] = []
    changed_ios_files: list[str] = []
    changed_ios_py: list[str] = []
    changed_ui_files: list[str] = []
    deleted_ui_files: list[str] = []

    for path in paths:
        if not well_formed(path):
            return TiaPlan("full", f"malformed path: {path!r}")
        if narrative_path(path):
            # Narrative docs do not affect Python unit tests unless deleted in a
            # way that could affect non-doc invariants; require file existence
            # only for non-narrative paths (test_ci_docs_only guards narrative).
            continue
        if path in ALWAYS_FULL_FILES or path.startswith(ALWAYS_FULL_PREFIXES):
            return TiaPlan("full", f"shared/protected path requires full suite: {path}")

        disk_path = repo_root / path
        if disk_path.is_symlink():
            return TiaPlan("full", f"symlink path requires full suite: {path}")

        if path.startswith("tests/"):
            if not is_unit_test_path(path):
                return TiaPlan("full", f"non-test helper/fixture under tests/: {path}")
            if not disk_path.exists():
                deleted_unit_tests.append(path)
            elif not disk_path.is_file():
                return TiaPlan("full", f"non-file path under tests/: {path}")
            else:
                changed_unit_tests.append(path)
            continue

        if path.startswith(ELIGIBLE_PRODUCT_ROOTS) and path.endswith(".py"):
            if not disk_path.is_file():
                return TiaPlan("full", f"deleted/renamed product module requires full suite: {path}")
            if _is_sensitive_product_path(path):
                return TiaPlan("full", f"security/runtime/package boundary requires full suite: {path}")
            changed_product_py.append(path)
            continue

        if path.startswith("ios/"):
            if not disk_path.is_file():
                return TiaPlan("full", f"deleted/renamed ios file requires full suite: {path}")
            changed_ios_files.append(path)
            if path.endswith(".py"):
                changed_ios_py.append(path)
            continue

        if path.startswith("ui/"):
            if not is_eligible_ui_path(path):
                return TiaPlan("full", f"protected/non-eligible UI path requires full suite: {path}")
            if disk_path.exists() and not disk_path.is_file():
                return TiaPlan("full", f"non-file path under ui/: {path}")
            if not disk_path.exists():
                deleted_ui_files.append(path)
            changed_ui_files.append(path)
            continue

        return TiaPlan("full", f"ineligible path requires full suite: {path}")

    if not (
        changed_unit_tests
        or deleted_unit_tests
        or changed_product_py
        or changed_ios_files
        or changed_ui_files
    ):
        return TiaPlan("full", "no TIA-eligible non-narrative paths found")

    tests_root = repo_root / "tests"
    if not tests_root.is_dir():
        return TiaPlan("full", "tests/ directory missing; failing closed to full suite")
    discovered = sorted(
        p.relative_to(repo_root).as_posix()
        for p in discover_unit_test_files(tests_root)
    )
    discovered_set = set(discovered)
    if not discovered_set:
        return TiaPlan("full", "no unit test files discovered; failing closed to full suite")

    selected: set[str] = set()
    runtime_ctx: _RuntimeMapContext | None = None
    runtime_fallback_reason: str | None = None
    runtime_map_used = False

    def _annotate(reason: str) -> str:
        if runtime_map_used and runtime_ctx is not None:
            return f"{reason} [runtime-map:{runtime_ctx.source_commit[:12]}]"
        if runtime_fallback_reason is not None:
            return f"{reason} [runtime-map fallback: {runtime_fallback_reason}]"
        return reason

    # Pure ios/ PR with no Python changes avoids full-repo AST parsing.
    if changed_ios_files:
        selected.update(select_ios_contract_tests(repo_root, discovered))

    if changed_ui_files:
        if deleted_ui_files:
            scenario_cited_ui = _scenario_cited_ui_files(repo_root)
            for deleted_ui in deleted_ui_files:
                if deleted_ui in scenario_cited_ui:
                    return TiaPlan(
                        "full",
                        _annotate(f"deleted UI path {deleted_ui} is cited in scenario catalog; failing closed"),
                    )
        try:
            selected.update(select_ui_contract_tests(repo_root, changed_ui_files, discovered))
        except (OSError, SyntaxError, ValueError) as exc:
            return TiaPlan("full", _annotate(f"UI AST dependency scan failed ({type(exc).__name__}); failing closed"))

    needs_ast = bool(changed_unit_tests or deleted_unit_tests or changed_product_py or changed_ios_py)
    if needs_ast:
        try:
            reverse, test_import_reverse, ephemeral_loader_files = _analyze_repo_python_graph(
                repo_root,
                extra_target_files=tuple(deleted_unit_tests),
            )
        except (OSError, SyntaxError, ValueError) as exc:
            return TiaPlan("full", _annotate(f"AST dependency graph failed ({type(exc).__name__}); failing closed"))

        if changed_product_py and (runtime_map is not None or runtime_map_path is not None):
            runtime_ctx, runtime_fallback_reason = _prepare_runtime_context(
                runtime_map=runtime_map,
                runtime_map_path=runtime_map_path,
                drifted_files=drifted_files,
                ast_verified_drifted_files=ast_verified_drifted_files,
                ast_exact_drifted_files=ast_exact_drifted_files,
                pr_changed_paths=frozenset(paths),
                expected_base_sha=expected_base_sha,
                require_verified_fetch=require_verified_fetch,
                discovered_set=discovered_set,
                repo_root=repo_root,
                reverse=reverse,
            )

        scenario_cited = _scenario_cited_test_files(repo_root)
        for deleted in deleted_unit_tests:
            importers = reverse.get(deleted)
            if importers:
                return TiaPlan(
                    "full",
                    _annotate(f"deleted test {deleted} has {len(importers)} reverse reference(s); failing closed"),
                )
            if deleted in scenario_cited:
                return TiaPlan(
                    "full",
                    _annotate(f"deleted test {deleted} is cited in scenario catalog; failing closed"),
                )

        # Static reverse closure for changed unit tests and ios Python files.
        non_product_seeds = [*changed_unit_tests, *changed_ios_py]
        if non_product_seeds:
            visited_non_product = _reverse_closure(reverse, non_product_seeds)
            selected.update(f for f in visited_non_product if f in discovered_set)

        if changed_unit_tests or deleted_unit_tests:
            for guard in TESTS_TREE_GUARD_TESTS:
                if guard in discovered_set:
                    selected.add(guard)
            if any(t in scenario_cited for t in changed_unit_tests):
                if SCENARIO_CITATION_TEST in discovered_set:
                    selected.add(SCENARIO_CITATION_TEST)

        if changed_product_py:
            if runtime_ctx is not None:
                ephemeral_test_seeds = sorted(f for f in ephemeral_loader_files if f.startswith("tests/"))
                ephemeral_loader_tests = (
                    _reverse_closure(test_import_reverse, ephemeral_test_seeds) & discovered_set
                )
                ephemeral_product_loaders = frozenset(
                    f for f in ephemeral_loader_files if not f.startswith("tests/")
                )
                # Always union complete recorded runtime test sets of AST-verified
                # bounded global invalidators before per-module fallback branches
                # so drifted/unobserved/fallback `continue` paths never skip them.
                selected.update(runtime_ctx.ast_verified_bounded_tests)

                for prod in changed_product_py:
                    if prod in runtime_ctx.unbounded_set:
                        return TiaPlan(
                            "full",
                            f"runtime map marks {prod} as unbounded "
                            f"(> {runtime_ctx.max_tests_per_module} tests or prefork baseline); "
                            f"using full 8 shards [runtime-map:{runtime_ctx.source_commit[:12]}]",
                        )

                    static_closure_prod = _reverse_closure(reverse, [prod])
                    indices = runtime_ctx.module_to_tests.get(prod)
                    runtime_tests = (
                        {
                            runtime_ctx.measured_test_files[idx]
                            for idx in indices
                            if runtime_ctx.measured_test_files[idx] in discovered_set
                        }
                        if indices is not None
                        else set()
                    )

                    if prod in runtime_ctx.drifted_set:
                        # File also drifted on master after source_commit -> fail closed to static AST
                        # (unioning any previously observed runtime tests so dynamic callers are kept).
                        selected.update(f for f in static_closure_prod if f in discovered_set)
                        selected.update(runtime_tests)
                        continue

                    if indices is None:
                        # Brand-new or unobserved product module -> fall back to static AST closure.
                        selected.update(f for f in static_closure_prod if f in discovered_set)
                        continue

                    if not runtime_tests:
                        # Every observed test was removed since source_commit -> fail closed to static AST.
                        selected.update(f for f in static_closure_prod if f in discovered_set)
                        continue

                    # Check drifted non-test Python files, their transitive consumers
                    # (whose lazy-import reachability may change via a drifted flag or
                    # helper), and non-test ephemeral loaders that statically depend on prod.
                    extra_runtime_dependents = (
                        (runtime_ctx.reachability_drifted_non_test | ephemeral_product_loaders)
                        & static_closure_prod
                    ) - {prod}
                    drifted_fallback = False
                    drifted_extra_tests: set[str] = set()
                    for dep in sorted(extra_runtime_dependents):
                        if dep in runtime_ctx.unbounded_set:
                            return TiaPlan(
                                "full",
                                f"dependent {dep} of {prod} is unbounded; "
                                f"using full 8 shards [runtime-map:{runtime_ctx.source_commit[:12]}]",
                            )
                        dep_indices = runtime_ctx.module_to_tests.get(dep)
                        if dep_indices is None:
                            # Unobserved drifted/ephemeral caller -> fail closed for prod.
                            drifted_fallback = True
                            break
                        drifted_extra_tests.update(
                            runtime_ctx.measured_test_files[idx]
                            for idx in dep_indices
                            if runtime_ctx.measured_test_files[idx] in discovered_set
                        )
                    if drifted_fallback:
                        selected.update(f for f in static_closure_prod if f in discovered_set)
                        selected.update(runtime_tests)
                        continue

                    runtime_map_used = True
                    # Sound union:
                    # 1. Bounded runtime test set (covers parent + child subprocesses on master)
                    # 2. Direct static test importers & string-literal/path/basename references
                    # 3. Static reverse closure over unmeasured/drifted tests & their test importers (<= 20)
                    # 4. Static reverse closure over tests with incomplete runtime telemetry
                    #    (sys.modules mutation, spec_from_file_location/runpy, custom-env/isolated subprocesses)
                    # 5. Runtime test sets of drifted bounded non-test modules, their transitive
                    #    consumers, and incomplete-telemetry product dependents + consumer tests
                    # (AST-verified bounded global invalidator tests are already unioned above.)
                    selected.update(runtime_tests)
                    selected.update(f for f in reverse.get(prod, ()) if f in discovered_set)
                    selected.update(static_closure_prod & runtime_ctx.unmeasured_tests)
                    selected.update(static_closure_prod & ephemeral_loader_tests)
                    selected.update(static_closure_prod & runtime_ctx.reachability_drifted_tests)
                    selected.update(drifted_extra_tests)
            else:
                visited_product = _reverse_closure(reverse, changed_product_py)
                selected.update(f for f in visited_product if f in discovered_set)

            changed_roots = {p.split("/", 1)[0] for p in changed_product_py}
            for guard, scanned_roots in PRODUCT_TREE_GUARD_TESTS.items():
                if guard in discovered_set and (changed_roots & set(scanned_roots)):
                    selected.add(guard)
            for prod in changed_product_py:
                try:
                    prod_text = (repo_root / prod).read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    return TiaPlan("full", _annotate(f"could not read {prod}; failing closed"))
                if "agent_sessions" in prod_text and SQLITE_SESSIONS_STORE_TEST in discovered_set:
                    selected.add(SQLITE_SESSIONS_STORE_TEST)

    selected_list = sorted(f for f in selected if f in discovered_set)
    if not selected_list:
        return TiaPlan("full", _annotate("TIA selected 0 unit test files; failing closed to full suite"))
    if len(selected_list) > MAX_SELECTED_FILES:
        return TiaPlan(
            "full",
            _annotate(f"TIA selected {len(selected_list)} files (> {MAX_SELECTED_FILES}); using full 8 shards"),
        )
    weight = _estimate_selected_weight(repo_root, selected_list)
    if weight > MAX_SELECTED_WEIGHT_SECONDS:
        return TiaPlan(
            "full",
            _annotate(
                f"TIA estimated weight {weight:.1f}s (> {MAX_SELECTED_WEIGHT_SECONDS:.0f}s); using full 8 shards"
            ),
        )

    categories: list[str] = []
    if changed_unit_tests or deleted_unit_tests:
        categories.append("tests")
    if changed_product_py:
        categories.append("leaf-python")
    if changed_ios_files:
        categories.append("ios")
    if changed_ui_files:
        if all(p.startswith("ui/design/") for p in changed_ui_files):
            categories.append("ui-design")
        elif any(p.startswith("ui/src/i18n/") for p in changed_ui_files):
            categories.append("ui-i18n")
        else:
            categories.append("ui-src")
    category_label = "+".join(categories)
    return TiaPlan(
        mode="selected",
        reason=_annotate(
            f"selected {len(selected_list)}/{len(discovered)} unit test file(s) "
            f"(~{weight:.0f}s total weight across 4 lanes) for {category_label} PR"
        ),
        selected_files=tuple(selected_list),
        estimated_weight_seconds=round(weight, 1),
    )
