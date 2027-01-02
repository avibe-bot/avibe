"""Run with python -IB test_letters.py; see README.md. No product imports at collection."""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import datetime as dt
import fcntl
import functools
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
from time import perf_counter as clock
from types import MethodType, SimpleNamespace
from uuid import uuid4

HEADROOM = 3 * 1024**3
MARK = "synthetic-letters-v1"
HERE = Path(__file__).resolve().parent
CURRENT = contextvars.ContextVar("sid", default=None)
WRITING = contextvars.ContextVar("writing", default=None)


def isolate(root, repo):
    home = root / "home"
    home.mkdir(exist_ok=True)
    assert home.resolve() == home and not any(p.is_symlink() for p in (home / ".avibe", home / ".avibe/state"))
    os.environ.clear()
    os.environ.update(
        HOME=str(home),
        USER="fixture",
        LOGNAME="fixture",
        PATH="/nonexistent",
        SHELL="/bin/sh",
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        AVIBE_ALLOW_DEV_STATE_MIGRATION="1",
        PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring",
        LC_ALL="C",
        TZ="UTC",
    )
    for key, path in {
        "AVIBE_HOME": ".avibe",
        "AVAULT_HOME": ".avault",
        "CODEX_HOME": ".codex",
        "CLAUDE_CONFIG_DIR": ".claude",
        "XDG_CACHE_HOME": ".cache",
        "XDG_CONFIG_HOME": ".config",
        "XDG_DATA_HOME": ".local/share",
        "XDG_STATE_HOME": ".local/state",
        "XDG_RUNTIME_DIR": ".run",
        "TMPDIR": "tmp",
    }.items():
        (home / path).mkdir(parents=True, exist_ok=True)
        os.environ[key] = str(home / path)
    os.chdir(home)
    tempfile.tempdir = str(home / "tmp")
    sys.path.insert(0, str(repo))

    def guard(event, args):
        if event in {
            "socket.connect",
            "socket.bind",
            "socket.sendto",
            "socket.getaddrinfo",
            "socket.gethostbyname",
            "subprocess.Popen",
            "os.system",
            "os.exec",
            "os.posix_spawn",
            "os.fork",
        }:
            raise PermissionError("offline fixture blocked " + event)
        if event == "sqlite3.connect":
            from urllib.parse import unquote

            filename = unquote(os.fsdecode(args[0]).removeprefix("file:").partition("?")[0])
            if filename != ":memory:" and not Path(filename).resolve().is_relative_to(home):
                raise PermissionError("out-of-fixture SQLite connection")
        if event == "open" and not isinstance(args[0], int):
            name, _, flags = args
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC) and name != os.devnull:
                if not Path(os.fsdecode(name)).resolve().is_relative_to(root):
                    raise PermissionError("out-of-fixture write")

    sys.addaudithook(guard)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["smoke", "seed", "run"])
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--label", default="trial")
    parser.add_argument("--mix", choices=["idle", "hour", "schema"])
    parser.add_argument("--quarter", type=int, choices=range(4))
    parser.add_argument("--switch", type=float, default=0.0)
    parser.add_argument("--pressure", type=int, default=0)
    parser.add_argument("--scale", type=float, default=1.0)
    parser.add_argument("--service-gc", action="store_true")
    parser.add_argument("--width", type=int)
    parser.add_argument("--cap", type=float, default=15.0)
    parser.add_argument("--width-target", choices=["core.session_turns:_START_LOT_SIZE"])
    parser.add_argument("--target-mb", type=int, default=28000, help="seed only, decimal MB")
    parser.add_argument("--deadline", type=int, default=300)
    cfg = parser.parse_args()
    if not sys.flags.isolated or not sys.dont_write_bytecode or not __debug__:
        parser.error("use python -IB, not -O")
    cfg.repo = cfg.repo.resolve(strict=True)
    if not (cfg.repo / "core/session_turns.py").is_file():
        parser.error("--repo must be the checkout")
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+", cfg.label) or cfg.deadline < 1:
        parser.error("bad label or deadline")
    if (cfg.width_target and cfg.width is None) or (cfg.width is not None and not 1 <= cfg.width <= 40):
        parser.error("--width must be 1..40 and is required with --width-target")
    if cfg.width is not None:
        cfg.width_target = "core.session_turns:_START_LOT_SIZE"
    if cfg.mode == "smoke":
        if cfg.root:
            parser.error("smoke always creates a fresh scratch directory beside this script")
        scratch = tempfile.TemporaryDirectory(dir=HERE, prefix="single-")
        root = Path(scratch.name)
    else:
        if sys.platform != "linux" or not cfg.root or not cfg.root.is_absolute():
            parser.error("seed/run require a disposable Linux runner and an absolute --root")
        root = cfg.root.resolve()
        if root.is_relative_to(cfg.repo) or root == HERE or not root.name.startswith("letter-bench-"):
            parser.error("use a new letter-bench-* directory outside the checkout")
        if cfg.mode == "seed":
            if not 1 <= cfg.target_mb <= 28000:
                parser.error("--target-mb must be in 1..28000")
            check_free(root.parent, cfg.target_mb * 1_000_000 + HEADROOM)
            root.mkdir(mode=0o700)
        elif not (root / MARK).is_file():
            parser.error("not a completed seed")
        check_free(root, HEADROOM)
    lock = (root / ".lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    cfg.root = root
    assert sys.platform == "linux" and os.environ.get("GITHUB_ACTIONS") == "true"
    isolate(root, cfg.repo)
    import pytest

    # The launcher and the collected test have different module identities.
    sys._letter_fixture = cfg
    config = root / "pytest.ini"
    config.write_text("[pytest]\n")
    return pytest.main(
        [
            "-c",
            str(config),
            "--noconftest",
            "-p",
            "no:cacheprovider",
            "-q",
            "-s",
            "--tb=short",
            "--disable-warnings",
            str(Path(__file__).resolve()),
        ]
    )


def check_free(path, needed):
    free = shutil.disk_usage(path).free
    if free < needed:
        raise SystemExit(f"Insufficient disk: {free} free bytes, need {needed}; use larger scratch storage")


def offline(mp):
    from vibe import backend_model_catalog, models_dev_catalog
    from core import web_push_notifications as push
    from storage import turn_speech
    from storage.state_switches import enabled_switches

    mp.setattr(backend_model_catalog, "schedule_remote_catalog_refresh", lambda: False)
    mp.setattr(models_dev_catalog, "_refresh_in_background", lambda: False)

    def unavailable(*args, **kwargs):
        raise OSError("offline")

    mp.setattr(models_dev_catalog, "_fetch_catalog", unavailable)
    for name in ("_send_to_enabled_subscriptions", "schedule_badge_reconciliation", "ring_again", "new_words"):
        mp.setattr(push, name, lambda *a, **kw: None)
    # Same final-message policy as tests/conftest.py::the_old_way; no send command or closing slip.
    mp.setattr(turn_speech, "switched_off", lambda conn, keys: set(keys) - enabled_switches(conn, keys))


@functools.lru_cache(maxsize=96)
def samples(day):
    # A daily 5-second sensor export, not a zero blob or database allocation trick.
    header = "station,date,time,temp_C,rh_pct,pressure_hPa,wind_m_s,lux,quality\n"
    date = dt.date(2026, 1, 1) + dt.timedelta(days=day)
    rows = []
    for i in range(17280):
        x = (i * 47 + day * 23) % 101
        sun = max(0, 180 - abs(i // 24 - 360))
        rows.append(
            f"STATION,{date},{i // 720:02d}:{i // 12 % 60:02d}:{5 * (i % 12):02d},{9 + sun / 15 + x / 50:.2f},"
            f"{83 - sun / 5 - x / 12:.1f},{1000 + x / 5:.1f},{x / 16:.2f},{sun * 318},{'check' if x == 100 else 'ok'}\n"
        )
    return header + "".join(rows)


def history(conn, scope, sid, station, days, directory):
    """Bulk-load only past, terminal work. All measured work goes through production writes."""
    from storage.agent_session_rows import create_agent_session_row
    from storage.message_deliveries import _canonical_json, _sha256_text, message_snapshot
    from core.agent_core.messages import ToolCallBlock, ToolResultMessage, message_to_dict, text
    from tests.agent_core.fakes import user, assistant

    create_agent_session_row(
        conn,
        scope_id=scope,
        session_id=sid,
        session_anchor=sid,
        agent_name="vibey",
        agent_backend="vibey",
        native_session_id=sid,
        model="test-model",
        workdir=str(directory),
        title=f"Station {station} quality review",
    )

    def payload(message):
        return {"version": 1, "message": message_to_dict(message)}

    rows, events, deliveries, turns, runs = [], [], [], [], []
    for day in range(days):
        key = f"{sid}_{day:02d}"
        tid, did, rid, call = ("t_" + key, "d_" + key, "r_" + key, "c_" + key)
        date = dt.date(2026, 1, 1) + dt.timedelta(days=day)
        stamp = f"{date}T23:59:00.000000Z"
        prompt = f"Count suspect measurements for station {station} on {date}."
        csv = samples(day).replace("STATION", station)
        if days == 1:
            csv = "\n".join(csv.splitlines()[:25])
        answer = f"{station} had {csv.count(',check')} flagged measurements on {date}."
        tool = ToolCallBlock(call, "read", {"path": f"exports/{station}/{date}.csv"})
        for j, kind, content, msg in [
            (1, "harness", prompt, user(prompt)),
            (2, "assistant", "Checking the export.", assistant("Checking the export.", calls=(tool,))),
            (4, "result", answer, assistant(answer)),
        ]:
            author = "harness" if j == 1 else "agent"
            rows.append(
                (
                    f"m{j}_" + key,
                    scope,
                    sid,
                    author,
                    kind,
                    author,
                    content,
                    json.dumps({"text": content, "model": payload(msg)}),
                    json.dumps({"turn_id": tid}),
                    stamp,
                    stamp,
                    stamp,
                    day * 4 + j,
                )
            )
        events.append(
            (
                "e_" + key,
                scope,
                sid,
                tid,
                rid,
                day * 4 + 3,
                json.dumps(payload(ToolResultMessage(call, "read", (text(csv),)))),
                stamp,
                stamp,
            )
        )
        snap = message_snapshot(
            scope_id=scope,
            session_id=sid,
            platform="avibe",
            author="harness",
            source="harness",
            message_type="harness",
            text=prompt,
        )
        digest = _sha256_text(prompt)
        deliveries.append(
            (did, sid, "m1_" + key, _sha256_text(_canonical_json(snap)), digest, tid, stamp, stamp, stamp)
        )
        turns.append((tid, sid, did, "vibey:" + tid, "a_" + key, prompt, digest, stamp, stamp, stamp, stamp))
        runs.append((rid, sid, prompt, prompt, answer, did, stamp, stamp, stamp, stamp))
    sql = conn.exec_driver_sql
    sql(
        "INSERT INTO messages(id,scope_id,session_id,platform,author,type,source,content_text,content_json,metadata_json,"
        "created_at,updated_at,read_at,context_seq) VALUES(?,?,?,'avibe',?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    sql(
        "INSERT INTO agent_events(id,scope_id,session_id,turn_id,run_id,platform,backend,event_type,visibility,context_seq,"
        "content_json,metadata_json,created_at,updated_at) VALUES(?,?,?,?,?,'avibe','vibey','tool_result','context',?,?,'{}',?,?)",
        events,
    )
    sql(
        "INSERT INTO message_deliveries(id,session_id,message_id,priority,state,snapshot_sha256,dispatch_sha256,turn_id,"
        "turn_role,turn_position,submitted_at,updated_at,materialized_at) VALUES(?,?,?,'p3','accepted',?,?,?,'initial',0,?,?,?)",
        deliveries,
    )
    sql(
        "INSERT INTO session_turns(id,session_id,initial_delivery_id,state,backend,native_turn_id,start_attempt_id,dispatch_text,"
        "dispatch_sha256,start_receipt_outcome,terminal_outcome,settled_by,created_at,updated_at,started_at,terminal_at) "
        "VALUES(?,?,?,'terminal','vibey',?,?,?,?,'accepted','completed','terminal_result',?,?,?,?)",
        turns,
    )
    sql(
        "INSERT INTO agent_runs(id,session_id,run_type,agent_backend,status,source_kind,prompt,message,result_text,delivery_id,"
        "cancel_requested,metadata_json,created_at,updated_at,started_at,completed_at) "
        "VALUES(?,?,'agent_run','vibey','succeeded','cli',?,?,?,?,0,'{}',?,?,?,?)",
        runs,
    )


def seed(cfg, engine, db, folder):
    from storage.settings_service import upsert_scope

    with engine.begin() as conn:
        scope = upsert_scope(
            conn, platform="avibe", scope_type="project", native_id="proj_stations", now="2026-01-01T00:00:00Z"
        )
    total = 0
    target = cfg.target_mb * 1_000_000 if cfg.mode == "seed" else 0
    with engine.connect() as conn:
        page = conn.exec_driver_sql("PRAGMA page_size").scalar_one()
        conn.commit()
        while True:
            with conn.begin():
                size = page * conn.exec_driver_sql("PRAGMA page_count").scalar_one()
            if size >= target:
                break
            if total % 8 == 0:
                check_free(cfg.root, HEADROOM)
                if total % 32 == 0:
                    print("seed", total, "sessions", size, "bytes", flush=True)
            with conn.begin():
                history(conn, scope, f"ses_archive_{total:06d}", f"S{total:06d}", 96, folder)
            total += 1
        busy, _, _ = conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)").one()
        assert not busy
    data = dict(
        scope=scope,
        db_bytes=db.stat().st_size,
        allocated_bytes=db.stat().st_blocks * 512,
        target_bytes=target,
        prior_sessions=total,
        prior_turns=96 * total,
        prior_messages=288 * total,
        prior_tool_results=96 * total,
        inode=db.stat().st_ino,
    )
    assert data["db_bytes"] >= target
    (cfg.root / MARK).write_text(json.dumps(data))
    print("SEED", json.dumps(data), flush=True)
    return data


def ms(seconds):
    return round(seconds * 1000, 3)


def observe_sql(samples):
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from storage.agent_session_rows import _WRITE_LOCK_RESERVATION_SQL

    def before(conn, cursor, statement, params, ctx, many):
        if statement == "BEGIN IMMEDIATE" or statement == _WRITE_LOCK_RESERVATION_SQL:
            ctx.letter_probe = ("reserve", clock())
        elif statement.startswith(("INSERT ", "UPDATE ", "DELETE ", "REPLACE ")):
            ctx.letter_probe = ("dml", clock())

    def finish(ctx, error=None):
        timing = getattr(ctx, "letter_probe", None)
        if timing:
            kind, start = timing
            samples.append((kind, ms(clock() - start), getattr(error, "sqlite_errorname", None), start))

    def after(conn, cursor, statement, params, ctx, many):
        finish(ctx)

    def failed(exc):
        finish(exc.execution_context, exc.original_exception)

    hooks = [("before_cursor_execute", before), ("after_cursor_execute", after), ("handle_error", failed)]
    for name, hook in hooks:
        event.listen(Engine, name, hook)

    def detach():
        for name, hook in hooks:
            event.remove(Engine, name, hook)

    return detach


def wire(engine, db, folder, mp, record, writes):
    from core import internal_server
    from core.agent_core.ai.provider import Done
    from core.controller import Controller
    from core.handlers.message_handler import MessageHandler
    from core.native_dispatch_phase import DISPATCH_PHASE_PREWRITE, set_dispatch_phase
    from core.runtime_work import RuntimeWorkSupervisor
    from core.scheduled_tasks import ScheduledTaskService
    from core.session_turns import SessionTurnManager
    from modules.agents.base import AgentRequest
    from modules.agents.service import AgentService
    from modules.agents.vibey import VibeyAgent
    from modules.agents.vibey.tools import ToolSuite
    from storage.sessions_service import SQLiteSessionsService
    from tests.agent_core.fakes import FakeJobHost, assistant
    from tests.test_vibey_agent import _Controller

    ctrl = _Controller(engine, "avibe")
    ctrl.im_clients = {"avibe": ctrl.im_client}
    ctrl.platform_settings_managers = {}
    ctrl.runtime_work_supervisor = RuntimeWorkSupervisor()
    for name in (
        "register_turn_sink pop_turn_sink get_turn_sink bind_context_to_turn_sink settle_bound_turn_sink "
        "mark_turn_complete _get_turn_sink_key set_agent_status set_agent_status_async _run_off_loop "
        "_agent_status_state _begin_agent_status_write _finish_agent_status_write _current_agent_status_seq "
        "_write_agent_status schedule_session_bind flush_session_bind drain_pending_session_binds"
    ).split():
        setattr(ctrl, name, MethodType(getattr(Controller, name), ctrl))
    ctrl._session_id_from_context = Controller._session_id_from_context
    ctrl.resolve_agent_for_context = lambda context: "vibey"
    sessions = SQLiteSessionsService(db)
    ctrl.sessions.bind_agent_session_by_id = lambda sid, native, **kw: sessions.bind_agent_session_by_id(
        session_id=sid, native_session_id=native, **kw
    )
    ctrl.agent_service = AgentService(ctrl)
    turns = ctrl.session_turns = SessionTurnManager(ctrl)
    turns._engine = engine
    ctrl.scheduled_task_service = ScheduledTaskService(ctrl)

    class OfflineModel:
        protocol = "anthropic"

        async def stream(self, request, cancel):
            sid = CURRENT.get()
            record[sid]["model"].append(clock())
            if request.on_upload is not None:
                await request.on_upload()
            yield Done(assistant("Report received for " + sid))

    model = OfflineModel()
    suite = ToolSuite(jobs=FakeJobHost(), create_tools=lambda *_: [], render_recovered=None, find_job=lambda _: None)
    agent = ctrl.agent = VibeyAgent(
        ctrl,
        engine=engine,
        providers=lambda protocol: model,
        tool_suite=suite,
        state_dir=Path.home() / ".avibe/state/agent_core",
    )
    ctrl.agent_service.register(agent)

    class Route:
        prepare_input_metadata = MessageHandler.prepare_input_metadata
        _input_user_name = MessageHandler._input_user_name

        async def handle(self, context, body, *, lifecycle_snapshot=None):
            sid = context.platform_specific["agent_session_id"]
            token = CURRENT.set(sid)
            try:
                record[sid]["handler"].append(clock())
                set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
                metadata = await self.prepare_input_metadata(context, human=record[sid]["human"])
                await ctrl.agent_service.handle_message(
                    "vibey",
                    AgentRequest(
                        context=context,
                        message=body,
                        user_message=body,
                        input_metadata=metadata,
                        working_path=str(folder),
                        base_session_id=sid,
                        composite_session_id=sid,
                        session_key="avibe::" + sid,
                        vibe_agent_model="test-model",
                        vibe_agent_backend="vibey",
                    ),
                )
            except BaseException as exc:
                record[sid]["errors"].append("handler: " + repr(exc)[:240])
                raise
            finally:
                CURRENT.reset(token)

        handle_user_message = handle_scheduled_message = handle

    ctrl.message_handler = Route()
    app = internal_server.create_app(ctrl)
    ctrl.probe_app = app
    assert Path(app.state.avibe_home).resolve() == Path.home() / ".avibe"
    assert ctrl.session_turn_gate.in_flight is turns.in_flight

    commit = turns._commit_native_start_db

    def receipt(**kw):
        result = commit(**kw)
        if result and result[0]:
            record[kw["session_id"]]["native"].append(clock())
        return result

    mp.setattr(turns, "_commit_native_start_db", receipt)
    store = agent._transcript
    write, attempt = store._write, store._try_commit

    def try_commit(*a, **kw):
        result = attempt(*a, **kw)
        row = WRITING.get()
        if row is not None:
            row["tries"] += 1
            if result[1] is not None:
                row["busy"] += 1
        return result

    async def measure(session_id, work, **kw):
        row = dict(
            sid=session_id, operation=work.__qualname__.split(".<locals>")[0], start=clock(), tries=0, busy=0, ok=False
        )
        writes.append(row)
        token = WRITING.set(row)
        try:
            result = await write(session_id, work, **kw)
            row["ok"] = True
            return result
        finally:
            row["end"] = clock()
            WRITING.reset(token)

    mp.setattr(store, "_try_commit", try_commit)
    mp.setattr(store, "_write", measure)
    return ctrl


async def exercise(cfg, engine, db, folder, seed_info, mp):
    from core.internal_server import _build_session_context
    from core.session_turns import DeliveryRequest

    smoke = cfg.mode == "smoke"
    count = 1 if smoke else 40
    prefix = "ses_" + uuid4().hex[:8]
    ids = [f"{prefix}_{i:02}" for i in range(count)]
    human = None if smoke else prefix + "_person"
    participants = ids + ([human] if human else [])
    record = {sid: dict(human=sid == human, handler=[], native=[], model=[], errors=[]) for sid in participants}
    writes, samples, errors = [], [], []
    ctrl = wire(engine, db, folder, mp, record, writes)
    turns = ctrl.session_turns
    scheduler = ctrl.scheduled_task_service
    requests = scheduler.request_store
    assert requests.sqlite_backend is not None
    with engine.begin() as conn:
        for index, sid in enumerate(participants):
            history(conn, seed_info["scope"], sid, f"LIVE{index:02}", 1, folder)
    claimed = []
    for sid in ids:
        queued = requests.enqueue_agent_run(
            session_id=sid,
            session_policy="existing",
            source_kind="cli",
            agent_backend="vibey",
            message="Acknowledge station report " + sid,
        )
        req = requests.claim(queued.id)
        assert req and req.request_type == "agent_run"
        record[sid]["run_id"] = req.id
        claimed.append(req)
    from scripts import writer_lab

    if cfg.mix:
        await writer_lab.measure_mix(cfg, engine, db, claimed[0], ids[0], ctrl.probe_app)
        return
    ctx = _build_session_context(human, user_id="workbench") if human else None
    from core.inbox_events import bus
    from core.runtime_recovery import SessionDeliveryRecoveryHandler
    from core.runtime_work import RuntimeWorkLane

    supervisor = ctrl.runtime_work_supervisor
    supervisor.register(RuntimeWorkLane.SESSION_DELIVERIES, SessionDeliveryRecoveryHandler(turns))
    await supervisor.activate()
    ready = asyncio.Event()
    finished = asyncio.Event()
    claimed_at, started, ended, runners = {}, {}, {}, {}

    def observe(event, payload):
        if event not in ("turn.start", "turn.end") or payload.get("session_id") not in record:
            return
        now, sid, tid = clock(), payload["session_id"], payload.get("turn_id")
        if event == "turn.end":
            if started.get(sid) == tid and tid:
                ended[sid] = now
                if len(ended) == len(participants):
                    finished.set()
            return
        claimed_at.setdefault(tid, now)
        if sid in started:
            record[sid]["errors"].append("duplicate turn.start")
        started[sid] = tid
        runners[sid] = turns.in_flight[sid].task
        if human and sid != human and len(started) == count // 2 and not ready.is_set():
            record[human]["due"] = now
            ready.set()

    subscription = bus.subscribe_callback(observe)
    execute = scheduler._execute_agent_run
    from storage import agent_session_rows

    reservations = {}
    original = agent_session_rows.try_reserve_write_lock

    def reserve(conn, **options):
        # Probe the exact Harness reservation, not every nowait writer in the process.
        if not options.get("busy_only"):
            return original(conn, **options)
        rid = sys._getframe(1).f_locals["execution_id"]
        record_attempt = reservations.setdefault(rid, {"first": clock(), "misses": 0})
        ok = original(conn, **options)
        if ok:
            record_attempt["elapsed"] = ms(clock() - record_attempt["first"])
        else:
            record_attempt["misses"] += 1
        return ok

    mp.setattr(agent_session_rows, "try_reserve_write_lock", reserve)

    async def scheduled(**kw):
        sid = kw["session_id"]
        record[sid]["scheduled"] = clock()
        result = await execute(**kw)
        if result.error:
            record[sid]["errors"].append(str(result.error)[:240])
        return result

    mp.setattr(scheduler, "_execute_agent_run", scheduled)

    async def person():
        await ready.wait()
        record[human]["submit"] = clock()
        await turns.deliver(
            DeliveryRequest(
                session_id=human,
                scope_id=seed_info["scope"],
                priority="p3",
                content="Has the station reported?",
                author_id="workbench",
                author_name="Operator",
            ),
            context=ctx,
        )
        record[human]["return"] = clock()

    async def dispatch(req):
        record[req.session_id]["dispatch"] = clock()
        await scheduler._execute_claimed_request(req)

    async def drive():
        jobs = [dispatch(r) for r in claimed]
        if human:
            jobs.append(person())
        results = await asyncio.gather(*jobs, return_exceptions=True)
        for sid, result in zip(participants, results):
            if isinstance(result, BaseException):
                record[sid]["errors"].append(repr(result)[:240])
        # Admission may return long before recovery claims the next lot. Neither
        # a gap in the projection nor the final admission is a completion signal.
        await finished.wait()
        for sid, result in zip(runners, await asyncio.gather(*runners.values(), return_exceptions=True)):
            if isinstance(result, BaseException):
                record[sid]["errors"].append("runner: " + repr(result)[:240])
        while turns.in_flight:
            await asyncio.sleep(0.005)
        await turns._join_all_pending_native_starts()
        await turns._drain_all_pending_terminals()
        await ctrl.drain_pending_session_binds()

    loop = asyncio.get_running_loop()
    detach = observe_sql(samples)
    writer_lab.start(cfg)
    origin = clock()
    period = 0.005
    last = origin
    stall = 0

    def pulse():
        nonlocal last, stall, timer
        now = clock()
        stall = max(stall, now - last - period)
        last = now
        timer = loop.call_later(period, pulse)

    timer = loop.call_later(period, pulse)
    job = asyncio.create_task(drive())
    try:
        done, _ = await asyncio.wait({job}, timeout=cfg.deadline)
        if not done:
            errors.append("deadline exceeded")
            job.cancel()
        else:
            job.result()
    except Exception as exc:
        errors.append(repr(exc)[:240])
        logging.exception("drive failed")
    finally:
        end = clock()
        writer_lab.stop(cfg)
        stall = max(stall, end - last - period)
        timer.cancel()
        bus.unsubscribe(subscription)
        detach()

    # Freeze measurements before post-run reads. The controller sees no sampling SQL during the burst.
    def timing(t):
        return ms(t - origin) if t is not None else None

    for w in writes:
        w["ms"] = ms(w.get("end", end) - w["start"])
        w["start_ms"] = timing(w["start"])
        w["end_ms"] = timing(w.get("end"))
    with engine.connect() as conn:
        for sid, row in record.items():
            prior = "t_" + sid + "_00"
            rows = (
                conn.exec_driver_sql(
                    "SELECT t.id,t.state,t.terminal_outcome,t.start_receipt_outcome,t.start_receipt_json,"
                    "t.native_turn_id,d.id did,d.state delivery_state,d.message_id FROM session_turns t "
                    "JOIN message_deliveries d ON d.id=t.initial_delivery_id WHERE t.session_id=? AND t.id<>?",
                    (sid, prior),
                )
                .mappings()
                .all()
            )
            msgs = (
                conn.exec_driver_sql(
                    "SELECT id,type,content_text FROM messages WHERE session_id=? AND context_seq>4 "
                    "ORDER BY context_seq",
                    (sid,),
                )
                .mappings()
                .all()
            )
            row["end_ms"] = timing(ended.get(sid))
            if sid not in ended:
                row["errors"].append("no matching turn.end")
            row["turn_count"] = len(rows)
            row["messages"] = [m["type"] for m in msgs]
            if len(rows) != 1:
                row["errors"].append("not exactly one new Turn")
            else:
                t = rows[0]
                row["turn_ms"] = timing(claimed_at.get(t["id"]))
                row["outcome"] = t["terminal_outcome"]
                if not (
                    t["start_receipt_outcome"] == "accepted"
                    and t["native_turn_id"]
                    and json.loads(t["start_receipt_json"]).get("kind") == "native_start"
                    and t["delivery_state"] == "accepted"
                ):
                    row["errors"].append("missing accepted native receipt or delivery")
                if t["state"] != "terminal" or t["terminal_outcome"] != "completed":
                    row["errors"].append("not completed")
                if (
                    row["messages"] != [("user" if row["human"] else "harness"), "result"]
                    or msgs[0]["id"] != t["message_id"]
                    or msgs[1]["content_text"] != "Report received for " + sid
                ):
                    row["errors"].append("bad transcript")
            if not row["human"]:
                run = requests.get_run(row["run_id"])
                row["run_status"] = run["status"] if run else None
                if not (run and run["status"] == "succeeded" and rows and run["delivery_id"] == rows[0]["did"]):
                    row["errors"].append("run not settled/linked")
                if "scheduled" not in row:
                    row["errors"].append("did not enter scheduled agent_run")
            for k in ("native", "model", "handler"):
                if len(row[k]) != 1:
                    row["errors"].append("expected one " + k)
                row[k + "_ms"] = [timing(at) for at in row.pop(k)]
            for k in ("dispatch", "scheduled", "due", "submit", "return"):
                if k in row:
                    row[k + "_ms"] = timing(row.pop(k))
            own = [w for w in writes if w["sid"] == sid and w["ok"] and w["tries"]]
            if not all(
                any(w["operation"].endswith(name) for w in own) for name in ("consume_input", "append_response")
            ):
                row["errors"].append("missing #7791 input/response commits")

    def through(key, group):
        values = [record[sid].get(key) for sid in group]
        if not all(values):
            return None
        return max(v[0] if isinstance(v, list) else v for v in values)

    def delay(key):
        if human and "due_ms" in record[human] and (value := record[human].get(key)) is not None and value != []:
            return round((value[0] if isinstance(value, list) else value) - record[human]["due_ms"], 3)

    waits = [t for k, t, e, s in samples if k == "reserve"]
    if not waits or not writes or len(runners) != len(participants) or through("turn_ms", participants) is None:
        errors.append("incomplete observations")
    if human and ("submit_ms" not in record[human] or "due_ms" not in record[human]):
        errors.append("person was not submitted")
    letter_delays = sorted(
        record[sid]["turn_ms"] - record[sid]["dispatch_ms"]
        for sid in ids
        if record[sid].get("turn_ms") is not None and "dispatch_ms" in record[sid]
    )
    starts = through("native_ms", participants)
    result = dict(
        label=cfg.label,
        mode=cfg.mode,
        seed=seed_info,
        width=cfg.width,
        width_target=cfg.width_target,
        dispatch_limit=count,
        turns_started=len(started),
        turns_ended=len(ended),
        sqlite=sqlite3.sqlite_version,
        python=sys.version.split()[0],
        cpu_count=os.cpu_count(),
        db_start_bytes=cfg.db_start,
        db_end_bytes=db.stat().st_size,
        offered=count,
        failed_sessions=sum(bool(r["errors"]) for r in record.values()),
        errors=errors,
        cap=cfg.cap,
        letter_p90_ms=letter_delays[int(0.9 * len(ids))] if len(letter_delays) == len(ids) else None,
        letter_max_ms=max(letter_delays, default=None),
        all_letter_turns_ms=through("turn_ms", ids),
        all_letter_native_ms=through("native_ms", ids),
        all_letter_model_ms=through("model_ms", ids),
        all_native_ms=through("native_ms", participants),
        all_turns_ms=through("turn_ms", participants),
        all_end_ms=through("end_ms", participants),
        all_model_ms=through("model_ms", participants),
        drain_ms=timing(end),
        max_loop_stall_ms=ms(stall),
        human_to_turn_ms=delay("turn_ms"),
        human_to_handler_ms=delay("handler_ms"),
        human_to_native_ms=delay("native_ms"),
        human_to_model_ms=delay("model_ms"),
        human_scheduling_ms=delay("submit_ms"),
        admission_finished=sum("elapsed" in r for r in reservations.values()),
        admission_failed_or_unfinished=sum("elapsed" not in r for r in reservations.values()),
        admission_busy=sum(r["misses"] for r in reservations.values()),
        admission_max_busy_retries=max((r["misses"] for r in reservations.values()), default=None),
        max_admission_wait_ms=max((r["elapsed"] for r in reservations.values() if "elapsed" in r), default=None),
        max_writer_wait_ms=max(waits, default=None),
        writer_reservations=len(waits),
        max_writer_wait_before_starts_ms=max(
            (t for k, t, e, s in samples if k == "reserve" and starts is not None and timing(s) <= starts), default=None
        ),
        max_dml_ms=max((t for k, t, e, s in samples if k == "dml"), default=None),
        sqlite_busy=sum(bool(e and ("BUSY" in e or "LOCKED" in e)) for k, t, e, s in samples),
        transcript_writes=len(writes),
        transcript_busy=sum(w["busy"] for w in writes),
        transcript_failed_or_unfinished=sum(not w["ok"] for w in writes),
        max_transcript_ms=max((w["ms"] for w in writes), default=None),
        max_transcript_busy_retries=max((w["busy"] for w in writes), default=None),
        transcript_over_5s=sum(w["ms"] >= 5000 for w in writes),
    )
    print("LETTERS", json.dumps(result, sort_keys=True), flush=True)
    output = dict(
        result,
        sessions=record,
        transcript=[{k: v for k, v in w.items() if k not in ("start", "end")} for w in writes],
        longest_reservations=sorted(
            [(t, timing(s), e or "") for k, t, e, s in samples if k == "reserve"], reverse=True
        )[:20],
    )
    (cfg.root / f"results-{cfg.label}.json").write_text(json.dumps(output, indent=2))
    if errors or result["failed_sessions"]:
        print("FAILURES", json.dumps({sid: r for sid, r in record.items() if r["errors"]})[:4000], flush=True)
    await ctrl.runtime_work_supervisor.stop()
    assert not errors and not result["failed_sessions"] and not result["transcript_failed_or_unfinished"]


def test_scheduled_letters(monkeypatch):
    if not hasattr(sys, "_letter_fixture"):
        import pytest

        pytest.skip("launch via python -IB test_letters.py")
    cfg = sys._letter_fixture
    if cfg.mode != "seed":
        from scripts import writer_lab

        writer_lab.install(monkeypatch, cfg)
    offline(monkeypatch)
    import websockets.asyncio.client  # noqa: F401 - fail before bulk seeding if dependencies are stale
    from config import paths
    from storage.db import dispose_cached_sqlite_engines, get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    import core.session_turns as owner

    assert Path(owner.__file__).resolve().is_relative_to(cfg.repo)
    if cfg.width_target:
        monkeypatch.setattr(owner, "_START_LOT_SIZE", cfg.width)
        monkeypatch.setattr(owner, "_START_LOT_SECONDS", cfg.cap)
    cfg.width = getattr(owner, "_START_LOT_SIZE", None)
    db = paths.get_sqlite_state_path().resolve()
    assert db.is_relative_to(cfg.root / "home") and db.exists() == (cfg.mode == "run")
    if cfg.mode == "run":
        info = json.loads((cfg.root / MARK).read_text())
        assert db.stat().st_ino == info["inode"] and db.stat().st_size >= info["db_bytes"]
        assert not (cfg.root / f"results-{cfg.label}.json").exists(), "use a unique --label"
    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    folder = Path.home() / "stations"
    folder.mkdir(exist_ok=True)
    try:
        if cfg.mode != "run":
            info = seed(cfg, engine, db, folder)
        if cfg.mode != "seed":
            cfg.db_start = db.stat().st_size
            assert db.stat().st_ino == info["inode"]
            asyncio.run(exercise(cfg, engine, db, folder, info, monkeypatch))
    finally:
        dispose_cached_sqlite_engines()


if __name__ == "__main__":
    raise SystemExit(main())
