"""In-process read-only telemetry probe for RC performance recording inside an Incus guest.

Loaded via PYTHONPATH in a temporary systemd drop-in when AVIBE_RC_PERF_PROBE=1.
Inert unless AVIBE_RC_PERF_PROBE=1 and running as the UI server or controller process.

Tracks without changing product behavior:
- File opens via sys.addaudithook("open") (excluding probe output dir and /proc/<self>)
- Separate V2Config.load() (load-entry), config.json open(), and payload parse counters
- SQLAlchemy BEGIN IMMEDIATE transactions, uncached engine creations, and per-execution
  timestamped SQL events keyed by full normalized SQL digest (so window slicing uses
  exact execution timestamps and never merges queries sharing a long SELECT prefix)
- MobileStore BEGIN IMMEDIATE write transactions
- First-seen query samples per (db_path, query_id) written to a guest-local scratch file
  for post-window read-only EXPLAIN QUERY PLAN (raw parameters are never exported)
"""

from __future__ import annotations

import collections
import contextlib
import hashlib
import importlib.abc
import importlib.machinery
import json
import os
import re
import sys
import threading
import time

_WS_RE = re.compile(r"\s+")
_LEADING_COMMENT_RE = re.compile(r"^(?:\s*(?:--[^\n]*\n|/\*.*?\*/))+", re.DOTALL)
_STR_RE = re.compile(r"'[^']*'")
_NUM_RE = re.compile(r"\b\d+\b")
_EXPLAINABLE_PREFIXES = ("SELECT ", "WITH ", "UPDATE ", "DELETE ", "INSERT ")


def _detect_role() -> str | None:
    try:
        raw = open("/proc/self/cmdline", "rb").read()
        cmd = raw.replace(b"\0", b" ").decode("utf-8", "ignore")
    except OSError:
        cmd = " ".join(sys.argv)
    if "run_ui_server" in cmd or "vibe.ui_server" in cmd:
        return "ui"
    if "main.py" in cmd or "service_main.py" in cmd or "vibe.service_main" in cmd:
        return "controller"
    return None


def _strip_leading_comments(stmt: str) -> str:
    return _LEADING_COMMENT_RE.sub("", stmt or "").strip()


def _normalize_sql(stmt: str) -> str:
    """Return the complete normalized SQL statement without truncation."""
    cleaned = _strip_leading_comments(stmt)
    s = _WS_RE.sub(" ", cleaned)
    s = _STR_RE.sub("'?'", s)
    s = _NUM_RE.sub("?", s)
    return s


def _query_id(norm_sql: str) -> str:
    return hashlib.sha256(norm_sql.encode("utf-8")).hexdigest()[:16]


def _is_begin_immediate(stmt: str) -> bool:
    cleaned = _WS_RE.sub(" ", _strip_leading_comments(stmt)).upper()
    return cleaned.startswith("BEGIN IMMEDIATE")


def _sanitize_param_value(val: object) -> object:
    if val is None or isinstance(val, (str, int, float, bool)):
        return val
    if isinstance(val, (bytes, bytearray, memoryview)):
        return "x"
    return str(val)


def _sanitize_parameters(parameters: object, executemany: bool) -> object:
    if parameters is None:
        return None
    sample = parameters
    if executemany and isinstance(parameters, (list, tuple)) and parameters:
        sample = parameters[0]
    if isinstance(sample, dict):
        return {str(k): _sanitize_param_value(v) for k, v in sample.items()}
    if isinstance(sample, (list, tuple)):
        return [_sanitize_param_value(v) for v in sample]
    return None


def _install_probe() -> None:
    if os.environ.get("AVIBE_RC_PERF_PROBE") != "1":
        return
    role = _detect_role()
    if role is None:
        return

    out_dir = os.path.abspath(os.environ.get("AVIBE_RC_PERF_DIR", "/home/avibe/rc4probe/probe_out"))
    os.makedirs(out_dir, exist_ok=True)
    pid = os.getpid()
    telemetry_path = os.path.join(out_dir, f"telemetry_{role}_{pid}.jsonl")
    queries_path = os.path.join(out_dir, f"queries_{role}_{pid}.jsonl")
    ignore_prefixes = (
        out_dir + os.sep,
        "/proc/self/",
        f"/proc/{pid}/",
    )
    cfg_suffix = os.sep + "config.json"

    lock = threading.Lock()
    state: dict[str, object] = {
        "opens_total": 0,
        "opens_by_kind": collections.Counter(),
        "config_json_opens": 0,
        "v2config_loads": 0,
        "config_json_parses": 0,
        "uncached_engines": 0,
        "sqlite3_connects": 0,
        "sql_count": 0,
        "sql_total_ms": 0.0,
        "sql_begin_immediate": 0,
        "mobile_begin_immediate": 0,
        "hook_errors": {},
    }
    known_query_ids: set[str] = set()
    pending_new_queries: dict[str, str] = {}
    pending_sql_events: list[list[object]] = []
    seen_explain_samples: set[tuple[str, str]] = set()
    pending_query_samples: list[dict[str, object]] = []

    def _audit(event: str, args: tuple[object, ...]) -> None:
        if event == "open" and args:
            path_arg = args[0]
            if not isinstance(path_arg, (str, bytes, os.PathLike)):
                return
            try:
                path = os.fsdecode(path_arg)
            except Exception:
                return
            if path == out_dir or path.startswith(ignore_prefixes):
                return
            base = os.path.basename(path)
            is_cfg = path.endswith(cfg_suffix) or base == "config.json"
            if is_cfg:
                kind = "config.json"
            elif base.endswith((".sqlite", ".sqlite-wal", ".sqlite-shm", ".db", ".db-wal", ".db-shm")):
                kind = "sqlite:" + base
            elif base.endswith(".json"):
                kind = "json:" + os.path.basename(os.path.dirname(path))
            else:
                kind = "other"
            with lock:
                state["opens_total"] = int(state["opens_total"]) + 1  # type: ignore[arg-type]
                state["opens_by_kind"][kind] += 1  # type: ignore[index]
                if is_cfg:
                    state["config_json_opens"] = int(state["config_json_opens"]) + 1  # type: ignore[arg-type]
        elif event == "sqlite3.connect":
            with lock:
                state["sqlite3_connects"] = int(state["sqlite3_connects"]) + 1  # type: ignore[arg-type]

    sys.addaudithook(_audit)

    def _record_sql(db_path: str, stmt: str, parameters: object, executemany: bool, dt_ms: float) -> None:
        norm = _normalize_sql(stmt)
        if not norm:
            return
        qid = _query_id(norm)
        is_begin = _is_begin_immediate(stmt)
        upper = norm.upper()
        explainable = bool(db_path and db_path != ":memory:" and upper.startswith(_EXPLAINABLE_PREFIXES))
        t_exec = time.time()
        with lock:
            state["sql_count"] = int(state["sql_count"]) + 1  # type: ignore[arg-type]
            state["sql_total_ms"] = float(state["sql_total_ms"]) + dt_ms  # type: ignore[arg-type]
            if is_begin:
                state["sql_begin_immediate"] = int(state["sql_begin_immediate"]) + 1  # type: ignore[arg-type]
            if qid not in known_query_ids:
                known_query_ids.add(qid)
                pending_new_queries[qid] = norm
            pending_sql_events.append([round(t_exec, 6), qid, round(dt_ms, 3)])
            if explainable:
                key = (db_path, qid)
                if key not in seen_explain_samples:
                    seen_explain_samples.add(key)
                    pending_query_samples.append(
                        {
                            "t": t_exec,
                            "role": role,
                            "db_path": db_path,
                            "query_id": qid,
                            "norm_sql": norm,
                            "raw_sql": _strip_leading_comments(stmt),
                            "params": _sanitize_parameters(parameters, executemany),
                        }
                    )

    def _record_hook_error(key: str, reason: str) -> None:
        with lock:
            hook_errors: dict[str, str] = state["hook_errors"]  # type: ignore[assignment]
            hook_errors[key] = reason[:200]

    def _patch_v2_config(mod: object) -> None:
        cls = getattr(mod, "V2Config", None)
        if cls is not None and "load" in cls.__dict__:
            orig_load = cls.__dict__["load"].__func__

            def load(klass, *a, **kw):  # noqa: ANN001, ANN002, ANN003
                with lock:
                    state["v2config_loads"] = int(state["v2config_loads"]) + 1  # type: ignore[arg-type]
                return orig_load(klass, *a, **kw)

            cls.load = classmethod(load)
        else:
            _record_hook_error("config.v2_config.V2Config.load", "hook not applied: missing attribute")

        orig_mig = getattr(mod, "_migrate_config_payload_on_load", None)
        if orig_mig is not None:

            def mig(*a, **kw):  # noqa: ANN002, ANN003
                with lock:
                    state["config_json_parses"] = int(state["config_json_parses"]) + 1  # type: ignore[arg-type]
                return orig_mig(*a, **kw)

            setattr(mod, "_migrate_config_payload_on_load", mig)
        else:
            _record_hook_error(
                "config.v2_config._migrate_config_payload_on_load",
                "hook not applied: missing attribute",
            )

    def _patch_storage_db(mod: object) -> None:
        from sqlalchemy import event as sa_event

        orig_create = getattr(mod, "create_sqlite_engine", None)
        if orig_create is None:
            _record_hook_error("storage.db.create_sqlite_engine", "hook not applied: missing attribute")
            return

        def wrapped_create(*a, **kw):  # noqa: ANN002, ANN003
            frame = sys._getframe(1)
            if frame.f_code.co_name != "get_cached_sqlite_engine":
                with lock:
                    state["uncached_engines"] = int(state["uncached_engines"]) + 1  # type: ignore[arg-type]
            engine = orig_create(*a, **kw)
            raw_db = getattr(getattr(engine, "url", None), "database", None) or ""
            if raw_db.startswith("file://"):
                from urllib.parse import unquote, urlparse

                db_path = unquote(urlparse(raw_db).path)
            else:
                db_path = str(raw_db)

            @sa_event.listens_for(engine, "before_cursor_execute")
            def _before(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
                conn.info.setdefault("_rc_perf_t0", []).append(time.perf_counter())

            @sa_event.listens_for(engine, "after_cursor_execute")
            def _after(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
                stack = conn.info.get("_rc_perf_t0")
                if stack:
                    dt_ms = (time.perf_counter() - stack.pop()) * 1000.0
                    _record_sql(db_path, str(statement or ""), parameters, bool(executemany), dt_ms)

            @sa_event.listens_for(engine, "handle_error")
            def _on_error(exception_context):  # noqa: ANN001
                conn = getattr(exception_context, "connection", None)
                if conn is None:
                    return
                stack = conn.info.get("_rc_perf_t0")
                if stack:
                    stack.pop()

            return engine

        setattr(mod, "create_sqlite_engine", wrapped_create)

    def _patch_mobile_store(mod: object) -> None:
        cls = getattr(mod, "MobileStore", None)
        if cls is None:
            _record_hook_error("storage.mobile_store.MobileStore", "hook not applied: missing class")
            return
        orig_tx = getattr(cls, "transaction", None)
        if orig_tx is None:
            _record_hook_error("storage.mobile_store.MobileStore.transaction", "hook not applied: missing attribute")
            return

        @contextlib.contextmanager
        def wrapped_tx(self, *a, **kw):  # noqa: ANN001, ANN002, ANN003
            read_only = bool(kw.get("read_only", False))
            exclusive = bool(kw.get("exclusive", False))
            if not read_only and not exclusive:
                with lock:
                    state["mobile_begin_immediate"] = int(state["mobile_begin_immediate"]) + 1  # type: ignore[arg-type]
            with orig_tx(self, *a, **kw) as conn:
                yield conn

        cls.transaction = wrapped_tx

    targets = {
        "config.v2_config": _patch_v2_config,
        "storage.db": _patch_storage_db,
        "storage.mobile_store": _patch_mobile_store,
    }

    class _PerfFinder(importlib.abc.MetaPathFinder):
        _busy: set[str] = set()

        def find_spec(self, name, path, target=None):  # noqa: ANN001
            if name not in targets or name in self._busy:
                return None
            self._busy.add(name)
            spec = importlib.machinery.PathFinder.find_spec(name, path)
            if spec is None or spec.loader is None:
                return spec
            real_exec = spec.loader.exec_module

            def exec_module(module):  # noqa: ANN001
                real_exec(module)
                try:
                    targets[name](module)
                except Exception as exc:
                    with lock:
                        hook_errors: dict[str, str] = state["hook_errors"]  # type: ignore[assignment]
                        hook_errors[name] = repr(exc)[:200]

            spec.loader.exec_module = exec_module  # type: ignore[method-assign]
            return spec

    sys.meta_path.insert(0, _PerfFinder())

    def _dump() -> None:
        tick = 0
        while True:
            time.sleep(1.0)
            tick += 1
            with lock:
                events = list(pending_sql_events)
                pending_sql_events.clear()
                new_q = dict(pending_new_queries)
                pending_new_queries.clear()
                samples = list(pending_query_samples)
                pending_query_samples.clear()
                hook_errors = dict(state["hook_errors"])  # type: ignore[arg-type]
                rec: dict[str, object] = {
                    "t": time.time(),
                    "pid": pid,
                    "role": role,
                    "opens_total": state["opens_total"],
                    "config_json_opens": state["config_json_opens"],
                    "v2config_loads": state["v2config_loads"],
                    "config_json_parses": state["config_json_parses"],
                    "uncached_engines": state["uncached_engines"],
                    "sqlite3_connects": state["sqlite3_connects"],
                    "sql_count": state["sql_count"],
                    "sql_total_ms": round(float(state["sql_total_ms"]), 3),  # type: ignore[arg-type]
                    "sql_begin_immediate": state["sql_begin_immediate"],
                    "mobile_begin_immediate": state["mobile_begin_immediate"],
                    "sql_events": events,
                }
                if hook_errors:
                    rec["hook_errors"] = hook_errors
                if new_q:
                    rec["new_queries"] = new_q
                if tick % 5 == 0:
                    rec["opens_by_kind"] = dict(state["opens_by_kind"].most_common(20))  # type: ignore[union-attr]
            try:
                with open(telemetry_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec) + "\n")
            except OSError:
                pass
            if samples:
                try:
                    with open(queries_path, "a", encoding="utf-8") as fh:
                        for item in samples:
                            fh.write(json.dumps(item) + "\n")
                except OSError:
                    pass

    threading.Thread(target=_dump, name="rc-perf-probe", daemon=True).start()


_install_probe()
