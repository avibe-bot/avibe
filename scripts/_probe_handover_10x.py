#!/usr/bin/env python3
"""10-hop hosted macOS self-update button handover frequency & recovery probe.

Runs N consecutive real Desktop self-update button hops (V1 -> V2, e.g. rc41 -> rc42)
with active Turn + Watch + Command Task + OpenCode mid-command, returning to V1 via
back.sh between hops.

During every handover window, a 50ms watcher records every process carrying V1's
AVIBE_DESKTOP_RUNTIME_ID (pid, ppid, status, name, cmdline, AVIBE_DESKTOP_ROLE,
and whether cmdline was empty/unreadable -> _UNKNOWN_DESKTOP_ROLE).

Whenever HandoverFailed appears in bootstrap.log:
  1. Immediately snapshots survivors at t=0s, +1s, +2s + service.lock state.
  2. Records what a user sees (bootstrap.log tail, updater status JSON, /health,
     best-effort System Events window/button text).
  3. Tests quitting and reopening Avibe.app to prove whether V2 comes up cleanly
     and all staged work finishes once.
  4. Continues through all N hops to measure the exact failure frequency.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
import uuid

import psutil

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import _opencode_cut_helper as oc_helper  # noqa: E402
import _probe_rc37_row3_signed as row3  # noqa: E402

HOPS = int(os.environ.get("HANDOVER_HOPS", "10"))
FORCED_FAULT = os.environ.get("HANDOVER_FORCED_FAULT", "0") == "1"


def _read_handover_json(avibe_home: Path) -> tuple[dict[str, Any] | None, str | None]:
    path = avibe_home / "runtime" / "desktop-handover.json"
    if not path.is_file():
        return None, None
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except Exception as exc:
        return None, repr(exc)


def _start_service_lock_fault_blocker(avibe_home: Path) -> subprocess.Popen[str]:
    """External process (NO AVIBE_DESKTOP_RUNTIME_ID) that blocks on flock(service.lock)
    so the instant V1 exits, it grabs LOCK_EX and forces V2 handover exit 2."""
    lock_path = avibe_home / "runtime" / "service.lock"
    code = (
        "import fcntl, os, signal, sys, time\n"
        "p = sys.argv[1]\n"
        "fd = os.open(p, os.O_CREAT | os.O_RDWR, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('LOCKED', flush=True)\n"
        "stop = False\n"
        "def _h(*_): global stop; stop = True\n"
        "signal.signal(signal.SIGTERM, _h)\n"
        "while not stop: time.sleep(0.1)\n"
        "fcntl.flock(fd, fcntl.LOCK_UN)\n"
        "os.close(fd)\n"
    )
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("AVIBE_DESKTOP_RUNTIME")}
    return subprocess.Popen(
        [sys.executable, "-c", code, str(lock_path)],
        env=clean_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


def _try_click_ax_retry() -> dict[str, Any]:
    """Inspect deep AX elements (including AXWebArea) and click Try again / 重试 if found."""
    script = (
        'tell application "System Events"\n'
        '  if not (exists process "Avibe") then return "NO_AVIBE_PROCESS"\n'
        '  tell process "Avibe"\n'
        '    set frontmost to true\n'
        '    set foundText to ""\n'
        '    set clicked to "NONE"\n'
        '    repeat with w in windows\n'
        '      set foundText to foundText & "WIN:" & (name of w as text) & "\\n"\n'
        '      try\n'
        '        repeat with elem in entire contents of w\n'
        '          try\n'
        '            set r to role of elem as text\n'
        '            if r is "AXButton" then\n'
        '              set t to ""\n'
        '              try\n'
        '                set t to (title of elem as text)\n'
        '              end try\n'
        '              if t is "" then\n'
        '                try\n'
        '                  set t to (name of elem as text)\n'
        '                end try\n'
        '              end if\n'
        '              set foundText to foundText & "BTN:" & t & "\\n"\n'
        '              if clicked is "NONE" and (t contains "Try again" or t contains "Retry" or t contains "重试") then\n'
        '                click elem\n'
        '                set clicked to t\n'
        '              end if\n'
        '            else if r is "AXStaticText" then\n'
        '              set v to ""\n'
        '              try\n'
        '                set v to (value of elem as text)\n'
        '              end try\n'
        '              if v is not "" then set foundText to foundText & "TXT:" & v & "\\n"\n'
        '            end if\n'
        '          end try\n'
        '        end repeat\n'
        '      end try\n'
        '    end repeat\n'
        '    return "CLICKED:" & clicked & "\\n" & foundText\n'
        '  end tell\n'
        'end tell'
    )
    cp = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, timeout=15, check=False)
    out = cp.stdout.strip()
    clicked = out.splitlines()[0].split("CLICKED:", 1)[1] if out.startswith("CLICKED:") else "NONE"
    return {"rc": cp.returncode, "clicked": clicked, "out": out[:2000], "err": cp.stderr.strip()[:400]}


def _snapshot_runtime_carriers(runtime_id: str) -> list[dict[str, Any]]:
    """Inspect all live processes carrying AVIBE_DESKTOP_RUNTIME_ID == runtime_id."""
    out: list[dict[str, Any]] = []
    for proc in psutil.process_iter(["pid", "ppid", "name", "status"]):
        try:
            env = proc.environ()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            continue
        if env.get("AVIBE_DESKTOP_RUNTIME_ID") != runtime_id:
            continue
        env_role = env.get("AVIBE_DESKTOP_ROLE")
        cmdline_err: str | None = None
        try:
            argv = [str(x) for x in proc.cmdline()]
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError) as exc:
            argv = []
            cmdline_err = type(exc).__name__
        try:
            status = proc.status()
            running = proc.is_running()
            name = proc.name()
            ppid = proc.ppid()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            status = "gone"
            running = False
            name = proc.info.get("name") or ""
            ppid = proc.info.get("ppid") or 0

        cmd_joined = " ".join(argv)
        if not cmd_joined:
            inferred_role = "gone" if (not running or status == psutil.STATUS_ZOMBIE) else "unknown"
        elif env_role == "installer":
            inferred_role = "installer"
        elif "service_main.py" in cmd_joined or "vibe.service_main" in cmd_joined:
            inferred_role = "service"
        elif "ui_server" in cmd_joined or "vibe-ui" in cmd_joined:
            inferred_role = "ui"
        elif env_role == "opencode" and "serve" in argv:
            inferred_role = "opencode"
        else:
            inferred_role = None

        out.append(
            {
                "pid": proc.pid,
                "ppid": ppid,
                "name": name,
                "status": status,
                "running": running,
                "env_role": env_role,
                "inferred_role": inferred_role,
                "cmdline_empty": not bool(argv),
                "cmdline_err": cmdline_err,
                "cmdline_head": cmd_joined[:180],
            }
        )
    return out


class HandoverWatcher:
    """Poll V1 runtime carriers every 50ms during handover to catch fleeting exiting processes."""

    def __init__(self, old_runtime_id: str, old_service_pid: int) -> None:
        self.old_runtime_id = old_runtime_id
        self.old_service_pid = old_service_pid
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.t0 = 0.0
        self.service_gone_t: float | None = None
        self.post_service_events: list[dict[str, Any]] = []
        self.unknown_sightings: list[dict[str, Any]] = []

    def start(self) -> "HandoverWatcher":
        self.t0 = time.monotonic()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def _run(self) -> None:
        while not self._stop.is_set():
            dt = round(time.monotonic() - self.t0, 3)
            carriers = _snapshot_runtime_carriers(self.old_runtime_id)
            svc_alive = any(
                c["pid"] == self.old_service_pid and c["status"] not in ("gone", "zombie")
                for c in carriers
            )
            if self.service_gone_t is None and not svc_alive:
                self.service_gone_t = dt
            for c in carriers:
                if c["inferred_role"] == "unknown" or c["cmdline_empty"]:
                    self.unknown_sightings.append({"t_s": dt, **c})
            if self.service_gone_t is not None and carriers and len(self.post_service_events) < 80:
                self.post_service_events.append(
                    {
                        "t_s": dt,
                        "after_svc_exit_s": round(dt - self.service_gone_t, 3),
                        "carriers": carriers,
                    }
                )
            time.sleep(0.05)

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        return {
            "service_gone_t_s": self.service_gone_t,
            "unknown_sightings_count": len(self.unknown_sightings),
            "unknown_sightings_sample": self.unknown_sightings[:20],
            "post_service_events_count": len(self.post_service_events),
            "post_service_events_tail": self.post_service_events[-12:],
        }


def _inspect_user_visible_state(
    *,
    home: Path,
    avibe_home: Path,
    api: row3.LoopbackApiClient,
    status_path: Path,
    bootstrap_path: Path,
    boot_off: int,
) -> dict[str, Any]:
    health_status: int | None = None
    health_body: Any = None
    try:
        health_status, health_body = api.get_raw("/health", timeout=2.0)
    except Exception as exc:
        health_body = repr(exc)

    boot_new = ""
    if bootstrap_path.is_file():
        boot_new = bootstrap_path.read_bytes()[boot_off:].decode("utf-8", errors="replace")

    status_doc: Any = None
    if status_path.is_file():
        try:
            status_doc = json.loads(status_path.read_text(encoding="utf-8"))
        except Exception as exc:
            status_doc = repr(exc)

    # Best-effort macOS System Events query of visible Avibe windows/buttons/text.
    ax_script = (
        'tell application "System Events"\n'
        '  if exists process "Avibe" then\n'
        '    tell process "Avibe"\n'
        '      set out to ""\n'
        '      repeat with w in windows\n'
        '        set out to out & "WIN:" & (name of w as text) & "\\n"\n'
        '        try\n'
        '          repeat with b in buttons of w\n'
        '            set out to out & "BTN:" & (name of b as text) & "\\n"\n'
        '          end repeat\n'
        '        end try\n'
        '        try\n'
        '          repeat with s in static texts of w\n'
        '            set out to out & "TXT:" & (value of s as text) & "\\n"\n'
        '          end repeat\n'
        '        end try\n'
        '      end repeat\n'
        '      return out\n'
        '    end tell\n'
        '  else\n'
        '    return "NO_AVIBE_PROCESS"\n'
        '  end if\n'
        'end tell'
    )
    cp_ax = subprocess.run(
        ["/usr/bin/osascript", "-e", ax_script],
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )
    lock_info = row3.inspect_service_lock(avibe_home)
    return {
        "health_http": health_status,
        "health_body": health_body,
        "service_lock": lock_info,
        "updater_status": status_doc,
        "bootstrap_new_lines": [ln for ln in boot_new.splitlines() if ln.strip()][-25:],
        "ax_rc": cp_ax.returncode,
        "ax_out": cp_ax.stdout.strip()[:1000],
        "ax_err": cp_ax.stderr.strip()[:400],
    }


def _quit_and_reopen_app(
    *,
    app_dest: Path,
    case_root: Path,
    desktop_env: dict[str, str],
    owned_pids: set[int],
    tracker: row3.CaseProcessTracker,
    driver_children: list[subprocess.Popen[Any]],
) -> float:
    t0 = time.monotonic()
    census = row3.inspect_case_processes(case_root, tracker=tracker)
    for pid in census.app_pids:
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    row3.wait_until(
        lambda: len(row3.inspect_case_processes(case_root, tracker=tracker).app_pids) == 0,
        timeout=20.0,
        interval=0.2,
        label="reopen_wait_old_app_exit",
    )
    app_bin = app_dest / "Contents" / "MacOS" / "avibe-desktop"
    proc = subprocess.Popen(
        [str(app_bin)],
        cwd=case_root,
        env=desktop_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    owned_pids.add(proc.pid)
    tracker.observe(proc.pid)
    driver_children.append(proc)
    return round(time.monotonic() - t0, 2)


def main() -> int:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    row3.EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / f"handover-10x-{row3.V1_LABEL}-{row3.V2_LABEL}"
    shutil.rmtree(tmp, ignore_errors=True)
    case_root, dl_dir = tmp / "case", tmp / "dl"
    case_root.mkdir(parents=True, exist_ok=True)
    dl_dir.mkdir(parents=True, exist_ok=True)

    plan = row3.gate.plan_self_update(row3.V1_TAG, row3.V2_TAG)
    v1_spec, v2_spec = plan["previous"], plan["target"]
    home, avibe_home, desktop_env = row3.gate._prepare_env(case_root, seed_workbench=False)
    row3._seed_isolated_avault_machine_key(avibe_home)
    oc_wrapper, oc_version = oc_helper.seed_opencode_wrapper_and_permission(home)
    row3._seed_taken_over_cli_state(home, avibe_home)

    desktop_env["AVIBE_PORT"] = str(row3.PORT)
    desktop_env.pop("AVAULT_STORE", None)
    desktop_env.pop("AVAULT_HOME", None)
    status_path = home / row3.gate.UPDATE_STATUS_REL
    channel_path = home / row3.gate.UPDATE_CHANNEL_REL
    bootstrap_path = home / "Library" / "Application Support" / "bot.avibe.desktop" / "bootstrap.log"

    from config.v2_config import V2Config
    from core.services.settings import default_config

    cfg_path = avibe_home / "config" / "config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    prev_ah = os.environ.get("AVIBE_HOME")
    os.environ["AVIBE_HOME"] = str(avibe_home)
    try:
        cfg = default_config()
        cfg.setup_completed = True
        cfg.platforms.enabled = []
        cfg.platforms.primary = "avibe"
        cfg.ui.setup_host = "127.0.0.1"
        cfg.ui.setup_port = row3.PORT
        cfg.save(cfg_path)
        V2Config.load(cfg_path, recover=False)
    finally:
        if prev_ah is None:
            os.environ.pop("AVIBE_HOME", None)
        else:
            os.environ["AVIBE_HOME"] = prev_ah

    row3.intel_smoke.PORT = row3.PORT
    row3.rc8.PORT = row3.PORT
    row3.gate.PORT = row3.PORT

    owned_pids: set[int] = set()
    driver_children: list[subprocess.Popen[Any]] = []
    tracker = row3.CaseProcessTracker()

    v1_ref = row3.gate._extract_signed_app(v1_spec, dl_dir, case_root / "Applications", token=token)
    v2_ref = row3.gate._extract_signed_app(v2_spec, dl_dir, case_root / "ref-v2", token=token)
    app_dest = v1_ref["app"]
    if row3.V1_SHA256 and v1_ref["dmg_sha256"] != row3.V1_SHA256:
        raise RuntimeError(f"v1_sha256_mismatch:{v1_ref['dmg_sha256']}")
    if row3.V2_SHA256 and v2_ref["dmg_sha256"] != row3.V2_SHA256:
        raise RuntimeError(f"v2_sha256_mismatch:{v2_ref['dmg_sha256']}")

    dummy_key = f"h10x-dummy-{uuid.uuid4().hex}"
    upstream = row3.MultiTurnMockUpstream(dummy_key=dummy_key)
    api = row3.LoopbackApiClient(row3.PORT)
    report: dict[str, Any] = {
        "schema_version": 1,
        "ok": False,
        "v1": row3.V1_TAG,
        "v2": row3.V2_TAG,
        "opencode_cli_version": oc_version,
        "hops_requested": HOPS,
        "hops": [],
        "summary": {},
        "error": None,
    }

    try:
        upstream_port = upstream.start()
        row3._log(f"[h10x] Launching signed {row3.V1_TAG} and hydrating...")
        proc1 = row3.gate._launch_and_hydrate(v1_ref, desktop_env, case_root, owned_pids, "_h10x_v1")
        driver_children.append(proc1)
        ps1 = row3.gate.evaluate_single_runtime(row3.gate._ps_case(case_root), v1_ref["slot_prefix"], proc1.pid)
        for p in (ps1["app"], ps1["service"], ps1["ui"]):
            owned_pids.add(int(p))
            tracker.observe(int(p))

        row3.gate._wait_ipc_dependencies(row3.partial(row3.gate._local_request, ipc_setup=True))
        row3.configure_loopback_route(api, upstream_port=upstream_port, dummy_key=dummy_key)

        project_dir = case_root / "project"
        project_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        project_id = api.call(
            "POST", "/api/projects", {"folder_path": str(project_dir), "display_name": "Handover 10x"}
        )["id"]
        sender_sid = api.call(
            "POST",
            "/api/sessions",
            {"project_id": project_id, "agent_backend": "vibey", "agent_name": "vibey", "model": row3.MID, "title": "h10x-sender"},
        )["id"]
        # Warm main partner (`ses_main`), pin model, wait until idle
        main_resp = api.call("GET", "/api/sessions/main")
        main_sess = main_resp.get("session") if isinstance(main_resp.get("session"), dict) else main_resp
        if main_sess.get("id") != "ses_main":
            raise RuntimeError(f"unexpected_main_session:{main_resp}")
        api.call("PATCH", "/api/sessions/ses_main", {"model": row3.MID})
        warm_tok = f"h10x_warm_{uuid.uuid4().hex[:8]}"
        warm_plan = upstream.register(warm_tok, hold_on_first_hit=False)
        api.call("POST", "/api/sessions/ses_main/messages", {"text": f"Warmup ROW6_TOKEN:{warm_tok}"})
        if not warm_plan.completed.wait(timeout=60.0):
            raise RuntimeError("warmup_timeout")
        row3.wait_until(
            lambda: api.call("GET", "/api/sessions/ses_main/turn-state").get("foreground") == "idle",
            timeout=30.0,
            label="main_warmup_idle",
        )

        src_id = (api.call("GET", "/api/models/sources").get("sources") or [])[0]["id"]
        oc_work_dir = case_root / "oc_work"
        oc_sid = oc_helper.configure_opencode_hub_session(
            api=api,
            opencode_wrapper=oc_wrapper,
            source_id=src_id,
            stored_model=row3.MID,
            project_dir=oc_work_dir,
            agent_name="h10x-opencode",
        )
        warm_s = oc_helper.warmup_opencode_session(api=api, upstream=upstream, oc_sid=oc_sid)
        row3._log(f"[h10x] OpenCode {oc_sid} warmed up in {warm_s}s")

        # Stage back.sh for fast V2 -> V1 reset between hops
        cache_dir = home / "Library" / "Caches" / "avibe-row6-back"
        cache_dir.mkdir(parents=True, exist_ok=True)
        script_path = cache_dir / "back.sh"
        shutil.copy2(row3.REPO_ROOT / "scripts" / "back.sh", script_path)
        script_path.chmod(0o755)
        (cache_dir / "back.env").write_text(
            f"TEAM_ID={row3.TEAM_ID}\n"
            f"V1_LABEL={row3.V1_LABEL}\nV1_TAG={row3.V1_TAG}\nV1_DMG={row3.V1_DMG}\nV1_SHA256={row3.V1_SHA256}\n"
            f"V2_LABEL={row3.V2_LABEL}\nV2_TAG={row3.V2_TAG}\nV2_DMG={row3.V2_DMG}\nV2_SHA256={row3.V2_SHA256}\n",
            encoding="utf-8",
        )
        for dmg in dl_dir.rglob("*.dmg"):
            shutil.copy2(dmg, cache_dir / dmg.name)
        base_invoke_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
            "HOME": str(home),
            "AVIBE_HOME": str(avibe_home),
            "AVIBE_APP_DEST": str(app_dest),
            "AVIBE_PORT": str(row3.PORT),
            "AVIBE_CACHE_DIR": str(cache_dir),
        }
        log_file = cache_dir / "back.log"

        if not row3._mirror_has_desktop_update(row3.V2_TAG, wait_s=480.0):
            raise RuntimeError(f"mirror_missing:{row3.V2_TAG}")

        s_v1 = row3.verify_station_processes(
            stage="initial_v1",
            case_root=case_root,
            avibe_home=avibe_home,
            api=api,
            expected_pkg_ver=v1_spec.package_version,
            tracker=tracker,
            check_clean_env=False,
            driver_children=driver_children,
        )

        for hop in range(1, HOPS + 1):
            lbl = f"hop{hop}"
            row3._log(f"[h10x] ===== HOP {hop}/{HOPS}: {row3.V1_LABEL} -> {row3.V2_LABEL} (BUTTON + OpenCode) =====")
            wl = row3.stage_partner_turn_and_waiting_message(
                label=lbl, api=api, upstream=upstream, avibe_home=avibe_home, home=home, sender_sid=sender_sid
            )
            wk = row3.stage_running_watch_and_command_task(
                label=lbl, case_root=case_root, api=api, upstream=upstream, avibe_home=avibe_home, home=home, project_id=project_id
            )
            oc = oc_helper.stage_opencode_mid_command(
                label=lbl,
                api=api,
                upstream=upstream,
                avibe_home=avibe_home,
                work_dir=oc_work_dir,
                oc_sid=oc_sid,
                expect_checkpoint=False,
                start_timeout=120.0,
            )

            old_rt = s_v1["desktop_runtime_id"]
            old_svc_pid = int(s_v1["service_pid"])
            prev_ho, _ = _read_handover_json(avibe_home)
            prev_ho_at = (prev_ho or {}).get("at")
            boot_off = bootstrap_path.stat().st_size if bootstrap_path.is_file() else 0
            watcher = HandoverWatcher(old_rt, old_svc_pid).start()

            t_hop0 = time.monotonic()
            mon = row3.PageAwayMonitor(api, expected_pkg_ver=v2_spec.package_version).start()
            row3.gate._trigger_self_update_install(
                v1_spec, v2_spec, plan["check_action"], s_v1["app_pid"], status_path, channel_path
            )

            # Race ready(V2) vs HandoverFailed in bootstrap.log!
            outcome = "timeout"
            dl = time.monotonic() + 180.0
            while time.monotonic() < dl:
                if bootstrap_path.is_file():
                    bnew = bootstrap_path.read_bytes()[boot_off:].decode("utf-8", errors="replace")
                    if "HandoverFailed" in bnew or 'runtime.start.receipt app="0.1.0" outcome="Failed"' in bnew:
                        outcome = "handover_failed"
                        break
                try:
                    st_r, r_body = api.get_raw("/ready", timeout=1.5)
                    if st_r == 200 and r_body.get("ready") is True:
                        st_v, v_body = api.get_raw("/api/version", timeout=1.5)
                        if st_v == 200 and v_body.get("current") == v2_spec.package_version:
                            outcome = "ready"
                            break
                except Exception:
                    pass
                time.sleep(0.2)

            hop_rec: dict[str, Any] = {
                "hop": hop,
                "outcome": outcome,
                "wall_to_signal_s": round(time.monotonic() - t_hop0, 2),
                "old_runtime_id": old_rt,
                "old_service_pid": old_svc_pid,
            }

            if outcome == "handover_failed":
                # Capture immediate t=0, +1s, +2s survivor snapshots + what user sees!
                t0_snaps = _snapshot_runtime_carriers(old_rt)
                user_view = _inspect_user_visible_state(
                    home=home, avibe_home=avibe_home, api=api,
                    status_path=status_path, bootstrap_path=bootstrap_path, boot_off=boot_off,
                )
                time.sleep(1.0)
                t1_snaps = _snapshot_runtime_carriers(old_rt)
                time.sleep(1.0)
                t2_snaps = _snapshot_runtime_carriers(old_rt)
                watch_res = watcher.stop()
                away = mon.finish()

                hop_rec.update(
                    {
                        "page_away_before_recovery": away,
                        "survivors_t0": t0_snaps,
                        "survivors_t1": t1_snaps,
                        "survivors_t2": t2_snaps,
                        "user_visible_state": user_view,
                        "watcher": watch_res,
                    }
                )
                row3._log(
                    f"[h10x] HOP {hop} HIT HandoverFailed! t0_carriers={t0_snaps} "
                    f"t1_carriers={t1_snaps} t2_carriers={t2_snaps} lock={user_view['service_lock']}"
                )
                # Save full failure snapshot immediately
                (row3.EVIDENCE_DIR / f"hop{hop}-handover-failed.json").write_text(
                    json.dumps(hop_rec, indent=2, sort_keys=True), encoding="utf-8"
                )
                # Test recovery: Quit and reopen Avibe.app!
                t_rec0 = time.monotonic()
                _quit_and_reopen_app(
                    app_dest=app_dest,
                    case_root=case_root,
                    desktop_env=desktop_env,
                    owned_pids=owned_pids,
                    tracker=tracker,
                    driver_children=driver_children,
                )
                try:
                    s_v2 = row3.verify_station_processes(
                        stage=f"{lbl}_v2_after_reopen",
                        case_root=case_root,
                        avibe_home=avibe_home,
                        api=api,
                        expected_pkg_ver=v2_spec.package_version,
                        tracker=tracker,
                        check_clean_env=False,
                        driver_children=driver_children,
                    )
                    reopen_s = round(time.monotonic() - t_rec0, 2)
                    hop_rec["reopen_recovered"] = True
                    hop_rec["reopen_seconds"] = reopen_s
                    hop_rec["reopen_version"] = s_v2["version"]
                    row3._log(f"[h10x] HOP {hop} RECOVERED BY QUIT+REOPEN in {reopen_s}s (ver={s_v2['version']})")
                except Exception as rec_exc:
                    hop_rec["reopen_recovered"] = False
                    hop_rec["reopen_error"] = repr(rec_exc)
                    report["hops"].append(hop_rec)
                    raise
            elif outcome == "ready":
                s_v2 = row3.verify_station_processes(
                    stage=f"{lbl}_v2_ready",
                    case_root=case_root,
                    avibe_home=avibe_home,
                    api=api,
                    expected_pkg_ver=v2_spec.package_version,
                    tracker=tracker,
                    check_clean_env=False,
                    driver_children=driver_children,
                )
                away = mon.finish()
                watch_res = watcher.stop()
                hop_rec.update(
                    {
                        "page_away_seconds": away.get("page_away_seconds"),
                        "watcher": watch_res,
                    }
                )
                row3._log(
                    f"[h10x] HOP {hop} PASS in {hop_rec['wall_to_signal_s']}s "
                    f"(page_away={away.get('page_away_seconds')}s, unknown_sightings={watch_res['unknown_sightings_count']})"
                )
            else:
                watch_res = watcher.stop()
                hop_rec["watcher"] = watch_res
                hop_rec["user_visible_state"] = _inspect_user_visible_state(
                    home=home, avibe_home=avibe_home, api=api,
                    status_path=status_path, bootstrap_path=bootstrap_path, boot_off=boot_off,
                )
                report["hops"].append(hop_rec)
                raise RuntimeError(f"hop{hop}_timeout_neither_ready_nor_handover_failed")

            # Read desktop-handover.json after every hop and compare `at` timestamp (per #6982)
            ho_doc, ho_err = _read_handover_json(avibe_home)
            hop_rec["desktop_handover_json"] = ho_doc
            hop_rec["desktop_handover_json_fresh"] = bool(
                ho_doc is not None and ho_doc.get("at") != prev_ho_at
            )
            if ho_err:
                hop_rec["desktop_handover_json_error"] = ho_err
            if hop_rec["desktop_handover_json_fresh"]:
                row3._log(f"[h10x] HOP {hop} fresh desktop-handover.json: {json.dumps(ho_doc)}")

            # Verify staged workload & OpenCode finished once after V2 is up!
            row3.verify_partner_workload_completed_once(
                workload=wl, api=api, upstream=upstream, avibe_home=avibe_home, home=home
            )
            row3.verify_watch_and_command_task_after_transition(
                workers=wk, api=api, upstream=upstream, avibe_home=avibe_home, home=home
            )
            oc_res = oc_helper.verify_opencode_after_cut(
                stage=oc, api=api, upstream=upstream, avibe_home=avibe_home, expect_checkpoint_cleaned=True
            )
            hop_rec["workload_and_opencode_ok"] = True
            hop_rec["opencode_cut_outcome"] = oc_res.get("cut_terminal_outcome")
            hop_rec["db_revision"] = s_v2.get("db_revision")
            if row3.EXPECT_DB_SUBSTR and row3.EXPECT_DB_SUBSTR not in str(s_v2.get("db_revision") or ""):
                raise RuntimeError(
                    f"hop{hop}_expected_db_{row3.EXPECT_DB_SUBSTR}_got_{s_v2.get('db_revision')!r}"
                )
            report["hops"].append(hop_rec)

            # Reset back to V1 via back.sh for next hop (if more hops remain)
            if hop < HOPS:
                off = log_file.stat().st_size if log_file.is_file() else 0
                row3._invoke_back_from_agent_shell(
                    script_path, [row3.V2_LABEL, row3.V1_LABEL], base_invoke_env, s_v2["desktop_runtime_id"]
                )
                rb = row3._wait_terminal(log_file, off, f"BACK ON {row3.V1_LABEL} ")
                if not rb["ok"]:
                    raise RuntimeError(f"hop{hop}_reset_to_v1_failed:{rb['last']}")
                s_v1 = row3.verify_station_processes(
                    stage=f"{lbl}_back_v1",
                    case_root=case_root,
                    avibe_home=avibe_home,
                    api=api,
                    expected_pkg_ver=v1_spec.package_version,
                    tracker=tracker,
                    check_clean_env=False,
                    driver_children=driver_children,
                )

        # Explicit clean App quit + reopen check on V2 (covers List A.8 inside A.1)
        t_reopen0 = time.monotonic()
        reopen_quit_s = _quit_and_reopen_app(
            app_dest=app_dest,
            case_root=case_root,
            desktop_env=desktop_env,
            owned_pids=owned_pids,
            tracker=tracker,
            driver_children=driver_children,
        )
        s_v2_reopened = row3.verify_station_processes(
            stage="final_v2_quit_and_reopen",
            case_root=case_root,
            avibe_home=avibe_home,
            api=api,
            expected_pkg_ver=v2_spec.package_version,
            tracker=tracker,
            check_clean_env=False,
            driver_children=driver_children,
        )
        report["final_app_quit_reopen"] = {
            "ok": True,
            "quit_relaunch_s": reopen_quit_s,
            "total_ready_s": round(time.monotonic() - t_reopen0, 2),
            "version": s_v2_reopened["version"],
        }
        row3._log(f"[h10x] Final clean App quit+reopen PASS: {report['final_app_quit_reopen']}")

        # Optional post-install forced-fault test (HANDOVER_FORCED_FAULT=1):
        # Forces real HandoverFailed via external service.lock holder, releases lock,
        # inspects user-visible UI, tests Try again button AND Quit+Reopen recovery.
        if FORCED_FAULT:
            row3._log("[h10x] ===== FORCED FAULT TEST (Try again + Quit/Reopen) =====")
            off = log_file.stat().st_size if log_file.is_file() else 0
            row3._invoke_back_from_agent_shell(
                script_path, [row3.V2_LABEL, row3.V1_LABEL], base_invoke_env, s_v2_reopened["desktop_runtime_id"]
            )
            rb = row3._wait_terminal(log_file, off, f"BACK ON {row3.V1_LABEL} ")
            if not rb["ok"]:
                raise RuntimeError(f"forced_fault_reset_to_v1_failed:{rb['last']}")
            s_ff = row3.verify_station_processes(
                stage="forced_fault_v1",
                case_root=case_root,
                avibe_home=avibe_home,
                api=api,
                expected_pkg_ver=v1_spec.package_version,
                tracker=tracker,
                check_clean_env=False,
                driver_children=driver_children,
            )
            blocker = _start_service_lock_fault_blocker(avibe_home)
            try:
                boot_off = bootstrap_path.stat().st_size if bootstrap_path.is_file() else 0
                row3.gate._trigger_self_update_install(
                    v1_spec, v2_spec, plan["check_action"], s_ff["app_pid"], status_path, channel_path
                )
                hit_fault = False
                dl = time.monotonic() + 120.0
                while time.monotonic() < dl:
                    if bootstrap_path.is_file():
                        bnew = bootstrap_path.read_bytes()[boot_off:].decode("utf-8", errors="replace")
                        if "HandoverFailed" in bnew or 'outcome="Failed"' in bnew:
                            hit_fault = True
                            break
                    time.sleep(0.2)
            finally:
                try:
                    blocker.terminate()
                    blocker.wait(timeout=5.0)
                except Exception:
                    blocker.kill()
            time.sleep(1.5)
            ff_view = _inspect_user_visible_state(
                home=home, avibe_home=avibe_home, api=api,
                status_path=status_path, bootstrap_path=bootstrap_path, boot_off=boot_off,
            )
            ff_ho, _ = _read_handover_json(avibe_home)
            ax_retry = _try_click_ax_retry()
            try_again_ok = False
            try_again_s = None
            t_ta0 = time.monotonic()
            if ax_retry["clicked"] != "NONE":
                dl = time.monotonic() + 60.0
                while time.monotonic() < dl:
                    try:
                        st_r, r_body = api.get_raw("/ready", timeout=1.5)
                        if st_r == 200 and r_body.get("ready") is True:
                            try_again_ok = True
                            try_again_s = round(time.monotonic() - t_ta0, 2)
                            break
                    except Exception:
                        pass
                    time.sleep(0.5)
            # Also verify Quit+Reopen recovery (always run Quit+Reopen after inspecting Try again)
            t_qr0 = time.monotonic()
            _quit_and_reopen_app(
                app_dest=app_dest,
                case_root=case_root,
                desktop_env=desktop_env,
                owned_pids=owned_pids,
                tracker=tracker,
                driver_children=driver_children,
            )
            s_after_qr = row3.verify_station_processes(
                stage="forced_fault_after_quit_reopen",
                case_root=case_root,
                avibe_home=avibe_home,
                api=api,
                expected_pkg_ver=v2_spec.package_version,
                tracker=tracker,
                check_clean_env=False,
                driver_children=driver_children,
            )
            report["forced_fault"] = {
                "hit_handover_failed": hit_fault,
                "user_visible_state": ff_view,
                "desktop_handover_json": ff_ho,
                "try_again_ax": ax_retry,
                "try_again_recovered": try_again_ok,
                "try_again_seconds": try_again_s,
                "quit_reopen_recovered": True,
                "quit_reopen_seconds": round(time.monotonic() - t_qr0, 2),
                "quit_reopen_version": s_after_qr["version"],
            }
            row3._log(f"[h10x] FORCED FAULT RESULT: {json.dumps(report['forced_fault'], indent=2)}")

        passed = sum(1 for h in report["hops"] if h["outcome"] == "ready")
        failed = sum(1 for h in report["hops"] if h["outcome"] == "handover_failed")
        recovered = sum(1 for h in report["hops"] if h.get("reopen_recovered") is True)
        unknown_hops = sum(1 for h in report["hops"] if (h.get("watcher") or {}).get("unknown_sightings_count", 0) > 0)
        fresh_ho_hops = sum(1 for h in report["hops"] if h.get("desktop_handover_json_fresh") is True)
        report["summary"] = {
            "total_hops": len(report["hops"]),
            "passed_first_try": passed,
            "handover_failed_count": failed,
            "reopen_recovered_count": recovered,
            "hops_seeing_unknown_role_in_watcher": unknown_hops,
            "hops_with_fresh_desktop_handover_json": fresh_ho_hops,
            "final_app_quit_reopen_ok": report["final_app_quit_reopen"]["ok"],
        }
        report["ok"] = True
        row3._log(f"[h10x] DONE: {json.dumps(report['summary'])}")
        return 0
    except Exception as exc:
        report["error"] = repr(exc)
        row3._log(f"[h10x] FATAL: {exc!r}")
        return 1
    finally:
        upstream.close()
        for name, path in (
            ("bootstrap.log", bootstrap_path),
            ("vibe_remote.log", avibe_home / "logs" / "vibe_remote.log"),
            ("vibe_ui.log", avibe_home / "logs" / "vibe_ui.log"),
            ("back.log", home / "Library" / "Caches" / "avibe-row6-back" / "back.log"),
        ):
            if path.is_file():
                (row3.EVIDENCE_DIR / f"tail-{name}").write_text(
                    "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-300:]),
                    encoding="utf-8",
                )
        (row3.EVIDENCE_DIR / "handover-10x.json").write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(json.dumps(report["summary"] or {"error": report["error"]}, indent=2), flush=True)
        try:
            row3.gate._cleanup_rollback_row(
                f"h10x_{row3.V1_LABEL}_{row3.V2_LABEL}",
                case_root,
                home,
                [v2_ref["manifest"], v1_ref["manifest"]],
                desktop_env,
                owned_pids,
            )
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
