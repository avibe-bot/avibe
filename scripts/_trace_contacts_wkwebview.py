#!/usr/bin/env python3
"""Real macOS Desktop App (Avibe.app WKWebView 21624) 7-page trackpad-wheel & C++ sample diagnostic.

Measures stock rc45 / origin/master (and optional same-VM Candidate PR branch) across:
  1. /agents                       — 16 partners + quota/balance (document scroll)
  2. /contacts/product             — 18 left contacts + full partner card (~1700px)
  3. /contacts?view=mail&open=thr_001 — 100 mail threads + open 12-letter rich thread
  4. /skills                       — 40 skills (~2200px, document scroll)
  5. /vaults                       — 70 secrets (~5500px, document scroll)
  6. /inbox                        — 200 rows (control document-scroll page)
  7. /chat/ses_long_chat           — 120 rich messages (control inner overflow-y:auto scroller)

Tests BOTH real macOS continuous-phase trackpad CGEvent scroll gestures (small steps +
momentum tail, mid-gesture +y/-y reversal, and top-end rubber-band overscroll) AND
programmatic rAF scroll (48px smooth + 160px fast), Light & Dark, at 1360x860 window size.

Records per page/gesture:
  - wheel event count vs scroll event count, defaultPrevented count, sum(deltaY) vs actual scroll delta
  - wheel-to-first-scroll latency (ms), top-end overscroll min scrollY (rubber-band vs dead stop)
  - FPS, p50/p95/max frame times, >33ms/>50ms frame counts, long tasks
  - per-PID WebContent + GPU + avibe-desktop CPU%/RSS & Apple `/usr/bin/sample` C++ stacks
  - causal ablations on /vaults and /contacts/product:
      (a) stock rc45 (fixed -z-10 glow ON), (b) glow display:none,
      (c) inner main overflow-y:auto (h-screen), (d) drag region hidden.
"""

from __future__ import annotations

import ctypes
from datetime import datetime, timedelta, timezone
from functools import partial
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

import psutil

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
for p in (str(REPO_ROOT), str(SCRIPT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import _trace_archived_wkwebview as base  # noqa: E402

gate = base.gate
intel_smoke = base.intel_smoke
rc8 = base.rc8
TraceError = base.TraceError
_log = base._log

APP_TAG = os.environ.get("TRACE_APP_TAG", "gh-v3.2.15rc45")
PREV_TAG = os.environ.get("TRACE_PREV_TAG", "gh-v3.2.15rc44")
APP_SHA256 = os.environ.get(
    "TRACE_APP_SHA256",
    "b4e7c5a272d562e0d72fc8e1285bb63fe04894215eb5ab71af2c5857e7a5ffd5",
).strip()
UI_SRC_DIR = Path(os.environ["TRACE_UI_SRC_DIR"]).resolve()
UI_REF = os.environ.get("TRACE_UI_REF", "unknown")
CANDIDATE_UI_SRC_RAW = os.environ.get("TRACE_CANDIDATE_UI_SRC_DIR", "").strip()
CANDIDATE_UI_SRC_DIR = Path(CANDIDATE_UI_SRC_RAW).resolve() if CANDIDATE_UI_SRC_RAW else None
CANDIDATE_UI_REF = os.environ.get("TRACE_CANDIDATE_UI_REF", "").strip()
EVIDENCE_DIR = Path(
    os.environ.get(
        "TRACE_EVIDENCE_DIR",
        str(Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "trace-archived-wkwebview"),
    )
)
PORT = base.PORT
TRACE_MODE = os.environ.get("TRACE_MODE", "full_matrix").strip().lower()


def _iso(minutes_ago: int) -> str:
    return (datetime(2026, 12, 30, 4, 0, 0, tzinfo=timezone.utc) - timedelta(minutes=minutes_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class TrackpadWheelSender:
    """Native macOS continuous-phase pixel-unit trackpad scroll via CoreGraphics CGEvent."""

    # CGEventField constants from CGEventTypes.h
    kCGScrollWheelEventIsContinuous = 88
    kCGScrollWheelEventPointDeltaAxis1 = 96
    kCGScrollWheelEventScrollPhase = 99
    kCGScrollWheelEventMomentumPhase = 123
    # Scroll phases: Began=1, Changed=2, Ended=4, Cancelled=8
    PHASE_NONE = 0
    PHASE_BEGAN = 1
    PHASE_CHANGED = 2
    PHASE_ENDED = 4
    # Momentum phases: None=0, Begin=1, Continue=2, End=3
    MOM_NONE = 0
    MOM_BEGIN = 1
    MOM_CONTINUE = 2
    MOM_END = 3

    def __init__(self) -> None:
        self._cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        self._cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
        self._cg.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, _CGPoint, ctypes.c_uint32]
        self._cg.CGEventSetLocation.restype = None
        self._cg.CGEventSetLocation.argtypes = [ctypes.c_void_p, _CGPoint]
        self._cg.CGEventCreateScrollWheelEvent2.restype = ctypes.c_void_p
        self._cg.CGEventCreateScrollWheelEvent2.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int32,
        ]
        self._cg.CGEventSetIntegerValueField.restype = None
        self._cg.CGEventSetIntegerValueField.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int64]
        self._cg.CGEventPost.restype = None
        self._cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        self._cg.CFRelease.restype = None
        self._cg.CFRelease.argtypes = [ctypes.c_void_p]

    def _move(self, pt: _CGPoint) -> None:
        mv = self._cg.CGEventCreateMouseEvent(None, 5, pt, 0)
        if mv:
            self._cg.CGEventPost(0, mv)
            self._cg.CFRelease(mv)

    def _post_tick(
        self,
        pt: _CGPoint,
        delta_px: int,
        scroll_phase: int,
        mom_phase: int,
        *,
        mode: str = "continuous_phased",
    ) -> None:
        # kCGScrollEventUnitPixel = 0; negative wheel1 scrolls DOWN on macOS
        ev = self._cg.CGEventCreateScrollWheelEvent2(None, 0, 1, int(delta_px), 0, 0)
        if ev:
            self._cg.CGEventSetLocation(ev, pt)
            if mode in ("continuous_phased", "continuous_plain"):
                self._cg.CGEventSetIntegerValueField(ev, self.kCGScrollWheelEventIsContinuous, 1)
                self._cg.CGEventSetIntegerValueField(ev, self.kCGScrollWheelEventPointDeltaAxis1, int(delta_px))
            if mode == "continuous_phased":
                self._cg.CGEventSetIntegerValueField(ev, self.kCGScrollWheelEventScrollPhase, int(scroll_phase))
                self._cg.CGEventSetIntegerValueField(ev, self.kCGScrollWheelEventMomentumPhase, int(mom_phase))
            self._cg.CGEventPost(0, ev)
            self._cg.CFRelease(ev)

    def send_gesture(self, *, x: float, y: float, pattern: str, mode: str = "continuous_phased") -> dict[str, Any]:
        pt = _CGPoint(float(x), float(y))
        self._move(pt)
        time.sleep(0.06)
        posted = 0
        posted_delta_sum = 0
        t0 = time.monotonic()

        if pattern == "calibrate":
            for idx in range(12):
                ph = self.PHASE_BEGAN if idx == 0 else self.PHASE_CHANGED
                self._post_tick(pt, -24, ph, self.MOM_NONE, mode=mode)
                posted += 1
                posted_delta_sum += 24
                time.sleep(1.0 / 60.0)
            if mode == "continuous_phased":
                self._post_tick(pt, 0, self.PHASE_ENDED, self.MOM_NONE, mode=mode)
                posted += 1
            time.sleep(0.15)

        elif pattern == "move_outside":
            self._move(_CGPoint(4.0, 4.0))
            time.sleep(0.08)
            return {"pattern": pattern, "mode": mode, "events_posted": 0, "target": {"x": 4.0, "y": 4.0}}

        elif pattern == "fast_swipe":
            # Full-height continuous trackpad gesture: 2 fast swipes down (-44px x 26 + momentum) then 2 back up!
            for sign in (-1, -1, 1, 1):
                finger = [sign * d for d in (24, 32, 40, 48, 52, 56, 56, 52, 48, 44, 40, 36, 32, 28, 24, 20)]
                for idx, d in enumerate(finger):
                    ph = self.PHASE_BEGAN if idx == 0 else self.PHASE_CHANGED
                    self._post_tick(pt, d, ph, self.MOM_NONE, mode=mode)
                    posted += 1
                    posted_delta_sum += -d
                    time.sleep(1.0 / 60.0)
                if mode == "continuous_phased":
                    self._post_tick(pt, 0, self.PHASE_ENDED, self.MOM_NONE, mode=mode)
                    posted += 1
                    time.sleep(1.0 / 60.0)
                mom = [sign * d for d in (44, 40, 36, 32, 28, 24, 20, 16, 12, 8, 4)]
                for idx, d in enumerate(mom):
                    mp = self.MOM_BEGIN if idx == 0 else self.MOM_CONTINUE
                    self._post_tick(pt, d, self.PHASE_NONE, mp, mode=mode)
                    posted += 1
                    posted_delta_sum += -d
                    time.sleep(1.0 / 60.0)
                if mode == "continuous_phased":
                    self._post_tick(pt, 0, self.PHASE_NONE, self.MOM_END, mode=mode)
                    posted += 1
                time.sleep(0.08)

        elif pattern == "steps_momentum":
            # Two realistic trackpad swipes down with small finger steps + smooth momentum decay!
            for _swipe in range(2):
                finger = [-8, -12, -16, -20, -24, -26, -28, -26, -24, -22, -20, -18, -16, -14, -12, -10]
                for idx, d in enumerate(finger):
                    ph = self.PHASE_BEGAN if idx == 0 else self.PHASE_CHANGED
                    self._post_tick(pt, d, ph, self.MOM_NONE, mode=mode)
                    posted += 1
                    posted_delta_sum += -d
                    time.sleep(1.0 / 60.0)
                if mode == "continuous_phased":
                    self._post_tick(pt, 0, self.PHASE_ENDED, self.MOM_NONE, mode=mode)
                    posted += 1
                    time.sleep(1.0 / 60.0)
                # Momentum tail decaying from -24 down to -2
                mom = [-24, -22, -20, -18, -16, -15, -13, -12, -10, -9, -8, -7, -6, -5, -4, -3, -2, -2]
                for idx, d in enumerate(mom):
                    mp = self.MOM_BEGIN if idx == 0 else self.MOM_CONTINUE
                    self._post_tick(pt, d, self.PHASE_NONE, mp, mode=mode)
                    posted += 1
                    posted_delta_sum += -d
                    time.sleep(1.0 / 60.0)
                if mode == "continuous_phased":
                    self._post_tick(pt, 0, self.PHASE_NONE, self.MOM_END, mode=mode)
                    posted += 1
                time.sleep(0.12)

        elif pattern == "reversal":
            # Continuous trackpad gesture: 30 ticks down (-20px) immediately reversing to 30 ticks up (+20px)
            seq = ([-20] * 30) + ([20] * 30)
            for idx, d in enumerate(seq):
                ph = self.PHASE_BEGAN if idx == 0 else self.PHASE_CHANGED
                self._post_tick(pt, d, ph, self.MOM_NONE, mode=mode)
                posted += 1
                posted_delta_sum += -d
                time.sleep(1.0 / 60.0)
            if mode == "continuous_phased":
                self._post_tick(pt, 0, self.PHASE_ENDED, self.MOM_NONE, mode=mode)
                posted += 1
            time.sleep(0.12)

        elif pattern == "overscroll_top":
            # Starting at y=0, push upward (+24px -> negative deltaY -> pull past top) to test rubber-band
            for idx in range(24):
                ph = self.PHASE_BEGAN if idx == 0 else self.PHASE_CHANGED
                self._post_tick(pt, 24, ph, self.MOM_NONE, mode=mode)
                posted += 1
                posted_delta_sum += -24
                time.sleep(1.0 / 60.0)
            if mode == "continuous_phased":
                self._post_tick(pt, 0, self.PHASE_ENDED, self.MOM_NONE, mode=mode)
                posted += 1
            time.sleep(0.25)

        else:
            # Generic continuous scroll down then up (3s)
            for idx in range(90):
                d = -28 if idx < 45 else 28
                ph = self.PHASE_BEGAN if idx == 0 else self.PHASE_CHANGED
                self._post_tick(pt, d, ph, self.MOM_NONE, mode=mode)
                posted += 1
                posted_delta_sum += -d
                time.sleep(1.0 / 60.0)
            if mode == "continuous_phased":
                self._post_tick(pt, 0, self.PHASE_ENDED, self.MOM_NONE, mode=mode)
                posted += 1

        return {
            "pattern": pattern,
            "mode": mode,
            "events_posted": posted,
            "posted_down_px_net": posted_delta_sum,
            "wall_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "target": {"x": round(x, 1), "y": round(y, 1)},
        }


def _build_all_fixtures() -> dict[str, Any]:
    """Deterministic fixtures for ALL 7 pages (/agents, /contacts, /skills, /vaults, /inbox, /chat)."""
    # 16 partners so /agents AND /contacts left rail both scroll cleanly past 860px!
    base_bots = [
        ("main", "奶酪包", {"kind": "mascot"}, "主伙伴，统筹日常对话、全局记忆与任务派发", "vibey", True),
        ("product", "产品伙伴", {"kind": "emoji", "emoji": "🧭", "hue": 200}, "统筹产品方向、界面体验、设计稿评审与跨项目节奏", "product", False),
        ("steward", "管家", {"kind": "emoji", "emoji": "🛡️", "hue": 145}, "把关审批、上线退回、守住安全密钥与本机健康", "steward", False),
        ("woodpecker", "啄木鸟", {"kind": "emoji", "emoji": "🪵", "hue": 35}, "主动排查 Avibe、协作链路与环境中的隐性问题", "woodpecker", False),
        ("coo", "运营官", {"kind": "emoji", "emoji": "📣", "hue": 285}, "负责宣传运营、社区沟通与对外邮件往来", "coo", False),
        ("money", "赚钱", {"kind": "emoji", "emoji": "📈", "hue": 160}, "多模型投研与交易复盘，每日 10:00 深度汇报", "money", False),
        ("release", "发布负责人", {"kind": "emoji", "emoji": "🚀", "hue": 262}, "协调 RC 冻结、干跑、签名与全路回归验证", "release", False),
        ("design", "视觉设计", {"kind": "emoji", "emoji": "🎨", "hue": 330}, "维护设计帧、明暗双色 Token 与多端一致性", "design", False),
        ("ios_lead", "iOS 负责人", {"kind": "emoji", "emoji": "📱", "hue": 215}, "负责 iPhone 客户端体验、推送与 TestFlight 验收", "ios_lead", False),
        ("vault_lead", "保险库负责人", {"kind": "emoji", "emoji": "🔐", "hue": 180}, "守住 avault 边界、Passkey 授权与密钥兼容", "vault_lead", False),
        ("mail_lead", "邮件负责人", {"kind": "emoji", "emoji": "✉️", "hue": 240}, "维护伙伴邮箱、联系人往来与外部来信审核", "mail_lead", False),
        ("perf_lead", "性能优化", {"kind": "emoji", "emoji": "⚡", "hue": 48}, "主库瘦身、WKWebView 帧率与 CI 速度专项", "perf_lead", False),
        ("qa_lead", "回归校验", {"kind": "emoji", "emoji": "🧪", "hue": 120}, "新加坡回归环境与真实数据副本跨版本校验", "qa_lead", False),
        ("docs_lead", "文档伙伴", {"kind": "emoji", "emoji": "📚", "hue": 300}, "维护中英文公开文档与发版说明同步", "docs_lead", False),
        ("infra_lead", "基础设施", {"kind": "emoji", "emoji": "☁️", "hue": 195}, "维护隧道连接、托管控制面与证书轮换", "infra_lead", False),
        ("voice_lead", "语音设备", {"kind": "emoji", "emoji": "🎙️", "hue": 15}, "负责语音听写、播报与硬件伴侣联动", "voice_lead", False),
    ]
    bots = [
        {
            "handle": h,
            "display_name": dn,
            "avatar": av,
            "role": role,
            "agent_name": an,
            "session_id": f"ses_{h}",
            "builtin": builtin,
            "hide_details": True,
            "line": f"正在处理 {dn} 的当前版本走查与性能确认",
            "line_set_at": _iso(5 + i * 7),
            "last_turn_failed": False,
        }
        for i, (h, dn, av, role, an, builtin) in enumerate(base_bots)
    ]

    waits_items = [
        {
            "kind": "watch" if i % 2 == 0 else "task",
            "id": f"wtc_{i}",
            "name": name,
            "owner": {"session_id": "ses_product", "title": "产品伙伴", "handle": "product", "deleted": False},
            "lifecycle_state": "waiting",
            "health": "degraded" if i == 3 else "healthy",
            "consecutive_failures": 1 if i == 3 else 0,
            "problem": i == 3,
            "next_run_at": "2027-01-02T00:30:00Z" if i % 2 == 1 else None,
            "waiting_since": _iso(20 + i * 40),
            "finished_at": None,
            "runtime": {"running": i % 2 == 0},
        }
        for i, name in enumerate(
            [
                "Watch PR #7040 通讯录双栏独立滚动与流畅度验证",
                "2027-01-02 主库瘦身与磁盘空间复核简报",
                "等待 rc47 Stage 2 macOS + Windows 签名包落盘",
                "每日 09:30 CI 与 RC 耗时巡检",
                "监听 Vault 双 Passkey 回归结果回执",
            ]
        )
    ]

    cards = {
        b["handle"]: {
            "ok": True,
            "card": {
                "handle": b["handle"],
                "session_id": b["session_id"],
                "when": None,
                "line": b["line"],
                "line_set_at": b["line_set_at"],
                "last_turn_failed": False,
                "last_turn_error": None,
                "waits": waits_items if b["handle"] == "product" else waits_items[:2],
                "wait_count": len(waits_items) if b["handle"] == "product" else 2,
                "running_count": 3 if b["handle"] == "product" else 1,
                "directory": f"/Users/owner/.avibe/bots/{b['handle']}",
                "addresses": [
                    {"address": f"{b['handle']}@studio.avibe.bot", "writes_from": True},
                    {"address": f"{b['handle']}-notes@studio.avibe.bot", "writes_from": False},
                ],
            },
        }
        for b in bots
    }

    topics_all = [
        {
            "id": f"top_p{i}",
            "scope_id": None,
            "project_id": None,
            "title": title,
            "agent_id": None,
            "agent_name": None,
            "agent_backend": None,
            "agent_variant": None,
            "model": None,
            "reasoning_effort": None,
            "status": "active",
            "visibility": "topic",
            "partner": "product",
            "pinned": False,
            "agent_status": "idle",
            "workdir": None,
            "native_session_id": None,
            "created_at": _iso(10 + i * 45),
            "updated_at": _iso(10 + i * 45),
            "last_active_at": _iso(10 + i * 45),
            "metadata": {},
            "sentence": {"text": sent, "message_id": f"msg_top_p{i}", "at": _iso(10 + i * 45)},
            "sorted_at": _iso(10 + i * 45),
            "unread": 2 if i == 1 else (1 if i == 3 else 0),
            "capabilities": {"can_chat": True, "can_move": True, "can_edit": True},
        }
        for i, (title, sent) in enumerate(
            [
                ("通讯录左右双栏独立滚动与 WKWebView 流畅度优化", "已对齐基准夹具：1360x860 窗口下测完整伙伴卡片和 100 封邮件线程。"),
                ("3.2.15 稳定版封版验收清单与已知问题收口", "rc45 按钮更新 10/10 一次过绿，强造 exit 2 自愈与 Try again 均已实测通过。"),
                ("主库闲时压缩与在线瘦身首夜复核（#6226 / #6228）", "库文件近 8 小时零增长，freelist 达 268 MiB，01-02 早上复核多日曲线。"),
                ("桌面端背景光晕从 fixed attachment 改为独立静态层（#6980）", "真实 Avibe.app WKWebView 收件箱帧率从 17.8 提到 45.1 fps。"),
                ("邮件阅读页排版与移动端图片点击展开（#6995）", "桌面端双栏下左侧线程列表 100 行需要丝滑滚动，右侧读信窗独立滚动。"),
                ("Vault 双 Passkey 切换与旧版回滚兼容性走查", "两把钥匙加删、降级 rc43/rc42 再升回均已闭环。"),
            ],
            start=1,
        )
    ]

    friends_specs = [
        ("fr_1", "harbor", "wang@harbor", "小王 · Harbor", 18, 25),
        ("fr_2", "northstar", "lin@northstar", "林舟 · Northstar", 12, 65),
        ("fr_3", "cedar", "alex@cedar.dev", "Alex Chen", 9, 140),
        ("fr_4", "lantern", "mei@lantern", "周梅 · 设计合作", 7, 290),
        ("fr_5", "quartz", "ops@quartz.io", "Quartz Cloud Ops", 5, 480),
        ("fr_6", "pine", "kai@pine.works", "凯文 · 移动端", 4, 720),
    ]
    friends = [
        {
            "id": fid,
            "avibe": avibe_name,
            "address": addr,
            "name": name,
            "named": True,
            "remark": None,
            "since": "2026-11-12T08:00:00Z",
            "state": "friend",
            "added_by": {"kind": "owner", "bot": None},
            "key_changed": None,
            "same_owner": False,
            "last": _iso(mins),
            "with": [
                {"bot": "product", "name": "产品伙伴", "letters": cnt, "last": _iso(mins)},
                {"bot": "main", "name": "奶酪包", "letters": max(1, cnt // 3), "last": _iso(mins + 60)},
            ],
        }
        for fid, avibe_name, addr, name, cnt, mins in friends_specs
    ]
    own_avibes = [
        {
            "id": "own_sg",
            "avibe": "sg-reg",
            "name": "新加坡回归机",
            "since": "2026-11-20T04:00:00Z",
            "last": _iso(90),
            "partners": [{"name": "产品伙伴", "address": "product@sg-reg", "letters": 6, "last": _iso(90)}],
        },
        {
            "id": "own_macbook",
            "avibe": "travel-mac",
            "name": "出差 MacBook",
            "since": "2026-12-02T09:00:00Z",
            "last": _iso(410),
            "partners": [{"name": "奶酪包", "address": "main@travel-mac", "letters": 3, "last": _iso(410)}],
        },
    ]
    blocked = [
        {"id": "blk_1", "avibe": "promo-relay", "address": "news@promo-relay.example", "name": "自动推广发信机", "at": _iso(1440), "was": "request", "quiet": 3, "whole": False},
        {"id": "blk_2", "avibe": "unknown-bot", "address": "ping@unknown-bot.example", "name": None, "at": _iso(2880), "was": "request", "quiet": 1, "whole": True},
    ]
    mailboxes = {
        "available": True,
        "avibe": "studio",
        "strangers": True,
        "outside": "open",
        "sending": True,
        "bots": [
            {
                "bot": b["handle"],
                "open": True,
                "sent_open": 4 if b["handle"] == "product" else 1,
                "names": [
                    {
                        "name": b["handle"],
                        "note": "日常对外联系与合作沟通" if b["handle"] == "product" else "",
                        "writes_from": True,
                        "since": "2026-11-15T00:00:00Z",
                        "closed_at": None,
                        "back_until": None,
                        "returns": True,
                        "used": 24 if b["handle"] == "product" else 5,
                    }
                ],
            }
            for b in bots
        ],
    }

    partner_pool = [{"bot": b["handle"], "name": b["display_name"], "address": f"{b['handle']}@studio"} for b in bots[:6]]
    subjects = [
        "关于 3.2.15 桌面端通讯录双栏滚动与 WKWebView 帧率实测同步",
        "Q1 Design Review: split-pane scroll isolation & Dark theme polish",
        "新加坡回归环境 rc47 邮件链路走查记录与附件校验说明",
        "Release Notes Draft — English & Chinese parity check for v3.2.15",
        "合作方账号接入排期、代理通道确认与测试验收反馈",
        "Weekly Infrastructure Digest: SQLite freelist reuse & zero-growth window",
    ]
    snippets = [
        "今天在 1360×860 窗口下完整测了一遍通讯录与 100 封线程列表，左侧目录与右侧详情拆成独立滚区后互不干扰。",
        "Attached the before/after trace summary from hosted macOS 26 Avibe.app WKWebView 21624 covering Light and Dark themes.",
        "请确认这批外部联系人的备注名和默认发信地址是否按最新口径展示，如有需要调整直接回信即可。",
        "Following up on yesterday's sync: all 10 button-update hops passed first try with OpenCode mid-command.",
    ]
    threads = []
    for i in range(1, 101):
        tid = f"thr_{i:03d}"
        partner = partner_pool[(i - 1) % len(partner_pool)]
        is_unread = i <= 15
        count = 12 if i == 1 else (2 + (i % 5) if (i % 5) == 1 else 1)
        has_files = (i % 7) == 0 or i == 1
        is_stranger = i in (18, 37, 56, 74, 92)
        mine = (i % 4) == 0 and not is_unread and not is_stranger
        if is_stranger:
            party = {"kind": "stranger", "id": None, "name": f"外部来信方 {i}", "address": f"guest{i}@external-partner.example", "proven": False, "known": None}
        else:
            fr = friends[(i - 1) % len(friends)]
            party = {"kind": "friend", "id": fr["id"], "name": fr["name"], "address": fr["address"], "proven": True, "known": None}
        newest: dict[str, Any] = {"id": f"let_{i:03d}_last", "at": _iso(i * 19), "mine": mine, "text": snippets[(i - 1) % len(snippets)]}
        if mine:
            newest["state"] = "sent"
        threads.append(
            {
                "id": tid,
                "subject": f"[{i:03d}] {subjects[(i - 1) % len(subjects)]}",
                "partner": partner,
                "box": "all",
                "reason": None,
                "deleteOn": None,
                "unread": is_unread,
                "people": [party],
                "about": None if mine else party,
                "ours": mine,
                "count": count,
                "files": has_files,
                "asks": None,
                "newest": newest,
            }
        )
    thr1 = threads[0]
    thr1_party = thr1["people"][0]
    rich_letters = []
    for k in range(1, 13):
        is_mine = (k % 2) == 0
        body_md = (
            f"第 {k} 封往来同步（{'我方回复' if is_mine else '对方来信'}）：\n\n"
            f"1. 桌面端 1360×860 窗口下测真实 Mac 触控板手势（小步、惯性尾段、中途反向、顶端回弹）。\n"
            f"2. 对比智能 `/agents`、通讯录 `/contacts`、技能 `/skills`、保险库 `/vaults`、收件箱 `/inbox` 与长对话 `/chat`。\n"
            f"3. 核查每个 wheel 事件是否被拦截、从 wheel 到首次 scroll 移动的延迟，以及 WebContent/GPU C++ sample 栈。\n"
            f"补充说明（批次 #{k:02d}）：确定性夹具，浅色/深色双主题完整覆盖。"
        )
        lo: dict[str, Any] = {
            "id": f"let_001_{k:02d}" if k < 12 else "let_001_last",
            "who": thr1_party,
            "at": _iso((13 - k) * 45),
            "mine": is_mine,
            "text": body_md,
            "files": [],
            "later": [],
            "missing": [],
            "more_missing": 0,
            "cut": False,
            "replyTo": None,
        }
        if is_mine:
            lo["state"] = "sent"
            lo["from"] = thr1["partner"]["address"]
            lo["fromName"] = thr1["partner"]["name"]
            lo["subject"] = thr1["subject"]
        rich_letters.append(lo)
    thread_001 = {**thr1, "letters": rich_letters, "earlier": None, "last": rich_letters[-1]["id"], "blockable": False, "addable": False}

    # 40 realistic skills for /skills (~2200px tall) matching SkillsListResult / SkillBrief
    skills = [
        {
            "name": f"skill-{i:02d}-{'deploy' if i % 3 == 0 else ('audit' if i % 3 == 1 else 'browser')}",
            "scope": "global" if i <= 28 else "project",
            "path": f"/Users/owner/.agents/skills/skill-{i:02d}",
            "agents": [{"id": "vibey", "name": "Vibey"}, {"id": "product", "name": "产品伙伴"}] if i % 2 == 0 else [{"id": "vibey", "name": "Vibey"}],
            "description": f"技能 #{i:02d}：用于自动化检查、代码评审、回归测试与本地工作流编排的完整操作指引。",
            "version": "1.2.0",
            "tags": ["workflow", "automation"] if i % 2 == 0 else ["audit"],
            "installedAt": _iso(1000 + i * 30),
            "updatedAt": _iso(i * 15),
        }
        for i in range(1, 41)
    ]

    # 70 realistic vault secrets for /vaults (~5500px tall matching owner's 5894px /vaults!)
    vault_secrets = [
        {
            "name": f"{'PROD' if i % 3 == 0 else ('STAGING' if i % 3 == 1 else 'API')}_SERVICE_KEY_{i:03d}",
            "description": f"凭证 #{i:03d} — 用于自动化构建、外部网关认证与受保护签名调用的演示条目（非真实密钥）",
            "kind": "static",
            "protection": "protected" if i % 4 == 0 else "standard",
            "tags": ["prod", "gateway"] if i % 2 == 0 else ["ci", "internal"],
            "fields": ["value", "account_id"] if i % 3 == 0 else ["value"],
            "default_field": "value",
            "field_types": {},
            "fields_state": "ok",
            "signing_addresses": None,
            "signing_curve": None,
            "bitcoin_address_types": None,
            "signer_kind": None,
            "source": "user",
            "policy": {},
            "last_used_at": _iso(i * 17) if i % 2 == 0 else None,
            "use_count": (i * 3) % 41,
            "created_at": _iso(1000 + i * 60),
            "updated_at": _iso(i * 17),
        }
        for i in range(1, 71)
    ]

    # /api/agents + /api/models/bots + /api/models/quota + /api/models/balance for /agents
    agents_list = [
        {
            "name": b["agent_name"],
            "backend": "vibey",
            "model": "claude-opus-5-6" if i % 3 == 0 else ("gemini-4-neon-high" if i % 3 == 1 else "gpt-6.3-astra"),
            "description": b["role"],
            "is_default": b["handle"] == "main",
        }
        for i, b in enumerate(bots)
    ]
    models_bots = {
        "available": True,
        "bots": [
            {
                "handle": b["handle"],
                "model": agents_list[i]["model"],
                "reasoning_effort": "high",
                "state": "ok",
                "retry_at": None,
                "reason": None,
                "action_source": None,
                "current_source": {"id": "src_hub", "display_name": "Model Hub"},
                "usual": True,
            }
            for i, b in enumerate(bots)
        ],
    }
    models_quota = {
        "refresh_interval_seconds": 300,
        "sources": [
            {
                "source_id": "src_anth",
                "vendor": "anthropic",
                "display_name": "Claude",
                "account_label": "owner@studio",
                "plan": "max",
                "fetched_at": _iso(2),
                "state": "ok",
                "windows": [],
            },
            {
                "source_id": "src_oai",
                "vendor": "openai",
                "display_name": "Codex",
                "account_label": "owner@studio",
                "plan": "pro",
                "fetched_at": _iso(2),
                "state": "ok",
                "windows": [],
            },
            {
                "source_id": "src_goog",
                "vendor": "google",
                "display_name": "Gemini",
                "account_label": "owner@studio",
                "plan": "ultra",
                "fetched_at": _iso(2),
                "state": "ok",
                "windows": [],
            },
        ],
    }
    models_balance = {"refresh_interval_seconds": 300, "accounts": [], "unsupported": []}

    return {
        "bots": {"bots": bots},
        "cards": cards,
        "topics_all": topics_all,
        "waits_counts": {"ok": True, "counts": {"waiting": 18, "problem": 1}},
        "friends": {
            "available": True,
            "ordinary": True,
            "cannot_check": False,
            "friends": friends,
            "own": own_avibes,
            "own_asks": [],
            "proposals": [],
            "blocked": blocked,
        },
        "friends_count": {"available": True, "waiting": 1},
        "mailboxes": mailboxes,
        "threads": threads,
        "thread_001": thread_001,
        "skills": {
            "ok": True,
            "summary": {"global": 28, "project": 12},
            "filters": {"scope": "all", "agents": [{"id": "vibey", "name": "Vibey"}, {"id": "product", "name": "产品伙伴"}]},
            "skills": skills,
        },
        "vault_secrets": {"ok": True, "secrets": vault_secrets, "capabilities": {"can_manage": True}},
        "vault_grants": {"ok": True, "grants": []},
        "vault_requests": {"ok": True, "requests": []},
        "agents": {"agents": agents_list},
        "models_bots": models_bots,
        "models_quota": models_quota,
        "models_balance": models_balance,
    }


def _seed_inbox_and_long_chat_sqlite(db_path: Path) -> str:
    """Seed 200 active Inbox sessions + 1 long chat (`ses_long_chat`, 120 msgs) using exact schema."""
    import sqlite3

    sid = "ses_long_chat"
    now = datetime.now(timezone.utc)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        now_s = now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        # 1. Seed 200 active Inbox foreground sessions (real backend serves /api/inbox!)
        for i in range(200):
            ts = (now - timedelta(minutes=2 + i * 25)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            isid = f"sesinbx{i:06d}"
            title = f"收件箱会话 #{i + 1:03d} · 桌面端真实触控板滚动对照组"
            preview = f"第 {i + 1} 条收件箱预览：对比 200 行收件箱与能力四页在 macOS WKWebView 下的滚动响应。"
            read_at = None if i < 12 else ts
            conn.execute(
                """
                INSERT OR REPLACE INTO agent_sessions (
                    id, scope_id, agent_id, agent_name, agent_backend, agent_variant,
                    model, session_anchor, workdir, native_session_id, title, status,
                    visibility, pinned, agent_status, metadata_json, created_at,
                    updated_at, last_active_at
                ) VALUES (?, NULL, NULL, 'vibey', 'vibey', 'default', 'c-loopback-fixture',
                          ?, NULL, ?, ?, 'active', 'foreground', 0, 'idle', ?, ?, ?, ?)
                """,
                (
                    isid,
                    f"diag-anchor-{isid}",
                    f"native-{isid}",
                    title,
                    json.dumps({"title_source": "user"}, ensure_ascii=False),
                    ts,
                    ts,
                    ts,
                ),
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO messages (
                    id, scope_id, session_id, platform, author, type,
                    author_name, source, content_text, content_json, metadata_json,
                    created_at, updated_at, delivered_at, read_at, context_seq
                ) VALUES (?, NULL, ?, 'avibe', 'agent', 'result',
                          'vibey', 'agent', ?, ?, '{}', ?, ?, ?, ?, 1)
                """,
                (
                    f"msg_{isid}",
                    isid,
                    preview,
                    json.dumps({"text": preview}, ensure_ascii=False),
                    ts,
                    ts,
                    ts,
                    read_at,
                ),
            )

        # 2. Seed 1 long chat (`ses_long_chat`) with 120 rich messages for /chat inner-scroller control
        conn.execute(
            """
            INSERT OR REPLACE INTO agent_sessions (
                id, scope_id, agent_id, agent_name, agent_backend, agent_variant,
                model, session_anchor, workdir, native_session_id, title, status,
                visibility, pinned, agent_status, metadata_json, created_at,
                updated_at, last_active_at
            ) VALUES (?, NULL, NULL, 'vibey', 'vibey', 'default', 'c-loopback-fixture',
                      ?, NULL, ?, ?, 'active', 'foreground', 0, 'idle', ?, ?, ?, ?)
            """,
            (
                sid,
                f"diag-anchor-{sid}",
                f"native-{sid}",
                "长对话滚动对照组（120 条消息）",
                json.dumps({"title_source": "user"}, ensure_ascii=False),
                now_s,
                now_s,
                now_s,
            ),
        )
        for i in range(1, 121):
            ts = (now - timedelta(minutes=130 - i)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            is_user = (i % 2) == 1
            txt = (
                f"第 {i} 条对话消息（{'用户' if is_user else '助手'}）：\n"
                f"这是一段用于 macOS Avibe.app WKWebView 内部 overflow-y:auto 滚动对照组的多行正文，"
                f"包含技术说明与长文本段落，确保 `/chat/{sid}` 拥有超过 8,000px 的自然滚动高度。"
                f"对比 document-scroll 页面与 inner-scroller 页面在真实触控板 wheel 手势下的体感差异。"
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO messages (
                    id, scope_id, session_id, platform, author, type,
                    author_name, source, content_text, content_json, metadata_json,
                    created_at, updated_at, delivered_at, read_at, context_seq
                ) VALUES (?, NULL, ?, 'avibe', ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?, ?, ?)
                """,
                (
                    f"msg_lc_{i:03d}",
                    sid,
                    "user" if is_user else "agent",
                    "message" if is_user else "result",
                    "owner" if is_user else "vibey",
                    "user" if is_user else "agent",
                    txt,
                    json.dumps({"text": txt}, ensure_ascii=False),
                    ts,
                    ts,
                    ts,
                    ts,
                    i,
                ),
            )
        conn.execute(
            """
            INSERT OR REPLACE INTO agent_sessions (
                id, scope_id, agent_id, agent_name, agent_backend, agent_variant,
                model, session_anchor, workdir, native_session_id, title, status,
                visibility, pinned, agent_status, metadata_json, created_at,
                updated_at, last_active_at
            ) VALUES ('ses_working_eyes', NULL, NULL, 'vibey', 'vibey', 'default', 'c-loopback-fixture',
                      'diag-anchor-ses_working_eyes', NULL, 'native-ses_working_eyes',
                      '正在工作中的对话（👀 5 分钟页面开销实测）', 'active', 'foreground', 0, 'running', ?, ?, ?, ?)
            """,
            (
                json.dumps({"title_source": "user"}, ensure_ascii=False),
                now_s,
                now_s,
                now_s,
            ),
        )
        we_msgs = [
            ("msg_we_001", "user", "user", "owner", "user", "请帮我查一下今天的日志并整理要点。", 3),
            ("msg_we_002", "agent", "result", "vibey", "agent", "好的，我先看一下上下文，稍后给出结果。", 2),
            ("msg_we_003", "user", "user", "owner", "user", "顺便把异常的时间点也标出来，我看完直接发给伙伴。", 1),
        ]
        for idx, (mid, author, mtype, aname, src, txt, mins_ago) in enumerate(we_msgs, start=1):
            ts = (now - timedelta(minutes=mins_ago)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            conn.execute(
                """
                INSERT OR REPLACE INTO messages (
                    id, scope_id, session_id, platform, author, type,
                    author_name, source, content_text, content_json, metadata_json,
                    created_at, updated_at, delivered_at, read_at, context_seq
                ) VALUES (?, NULL, 'ses_working_eyes', 'avibe', ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?, ?, ?)
                """,
                (mid, author, mtype, aname, src, txt, json.dumps({"text": txt}, ensure_ascii=False), ts, ts, ts, ts, idx),
            )
        seen_ts = (now - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        conn.execute(
            """
            INSERT OR REPLACE INTO runtime_records (
                id, record_type, record_key, session_anchor, payload_json, created_at, updated_at
            ) VALUES ('seen:ses_working_eyes', 'seen', 'ses_working_eyes', 'ses_working_eyes', ?, ?, ?)
            """,
            (json.dumps({"message_id": "msg_we_003", "at": seen_ts, "read": True}), seen_ts, seen_ts),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return sid


def _build_diag_probe_js(probe_base_url: str) -> str:
    """In-WebView diagnostic probe measuring real wheel->scroll coupling, rAF FPS, overscroll, and ablations."""
    return r"""
(function () {
  if (window.__AVIBE_PERF_PROBE_INSTALLED__) return;
  window.__AVIBE_PERF_PROBE_INSTALLED__ = true;

  const PROBE_URL = __PROBE_URL__;
  const PROBE_ID = 'p_' + Math.random().toString(36).slice(2) + '_' + Date.now().toString(36);
  const origFetch = window.fetch.bind(window);
  const longTasks = [];

  try {
    if (typeof PerformanceObserver !== 'undefined') {
      const po = new PerformanceObserver((list) => {
        for (const e of list.getEntries()) {
          longTasks.push({ start_ms: Math.round(e.startTime), duration_ms: Math.round(e.duration) });
        }
      });
      po.observe({ type: 'longtask', buffered: true });
    }
  } catch (_) {}

  function nextFrame() { return new Promise((r) => requestAnimationFrame(() => r())); }
  function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }
  function percentile(sorted, p) {
    if (!sorted.length) return null;
    const idx = Math.min(sorted.length - 1, Math.max(0, Math.ceil((p / 100) * sorted.length) - 1));
    return Math.round(sorted[idx] * 100) / 100;
  }

  function summarizeDeltas(deltas, extra) {
    const clean = deltas.filter((d) => Number.isFinite(d) && d > 0 && d < 5000);
    const sorted = [...clean].sort((a, b) => a - b);
    const totalMs = clean.reduce((a, b) => a + b, 0);
    const meanMs = clean.length ? totalMs / clean.length : 0;
    const fps = meanMs > 0 ? 1000 / meanMs : 0;
    return Object.assign(
      {
        frames: clean.length,
        total_ms: Math.round(totalMs * 10) / 10,
        fps: Math.round(fps * 100) / 100,
        dt_mean_ms: Math.round(meanMs * 100) / 100,
        dt_p50_ms: percentile(sorted, 50),
        dt_p90_ms: percentile(sorted, 90),
        dt_p95_ms: percentile(sorted, 95),
        dt_p99_ms: percentile(sorted, 99),
        dt_max_ms: sorted.length ? Math.round(sorted[sorted.length - 1] * 100) / 100 : null,
        gt_20ms: clean.filter((d) => d > 20).length,
        gt_33ms: clean.filter((d) => d > 33.4).length,
        gt_50ms: clean.filter((d) => d > 50).length,
        gt_100ms: clean.filter((d) => d > 100).length,
      },
      extra || {}
    );
  }

  function resolveScrollTarget(selector) {
    if (selector && selector !== 'auto' && selector !== 'window') {
      const el = document.querySelector(selector);
      if (el && el.scrollHeight > el.clientHeight + 20) {
        return { kind: 'el', selector, el };
      }
    }
    if (selector === 'chat_auto') {
      let best = null, bestDelta = 0;
      for (const el of document.querySelectorAll('main *')) {
        const cs = getComputedStyle(el);
        const r = el.getBoundingClientRect();
        if ((cs.overflowY === 'auto' || cs.overflowY === 'scroll') && r.width > 350 && r.height > 300) {
          const d = el.scrollHeight - el.clientHeight;
          if (d > bestDelta) { best = el; bestDelta = d; }
        }
      }
      if (best) return { kind: 'el', selector: 'chat_inner_scroller', el: best };
    }
    const main = document.getElementById('app-shell-scroll');
    if (main) {
      const oy = getComputedStyle(main).overflowY;
      if ((oy === 'auto' || oy === 'scroll') && main.scrollHeight > main.clientHeight + 20) {
        return { kind: 'el', selector: '#app-shell-scroll', el: main };
      }
    }
    const se = document.scrollingElement || document.documentElement;
    return { kind: 'window', selector: 'window', el: se };
  }

  function readScrollY(t) { return t.kind === 'window' ? window.scrollY : t.el.scrollTop; }
  function writeScrollY(t, y) { if (t.kind === 'window') window.scrollTo(0, y); else t.el.scrollTop = y; }
  function maxScrollY(t) {
    if (t.kind === 'window') {
      const se = document.scrollingElement || document.documentElement;
      return Math.max(0, se.scrollHeight - window.innerHeight);
    }
    return Math.max(0, t.el.scrollHeight - t.el.clientHeight);
  }

  function screenCenterFor(target) {
    const r = target.kind === 'window'
      ? { left: 320, top: 120, width: Math.max(400, window.innerWidth - 360), height: Math.max(300, window.innerHeight - 160) }
      : target.el.getBoundingClientRect();
    // Return viewport-relative CSS coordinates; host converts using REAL macOS Quartz window rect
    // (WKWebView's window.screenY is unreliable / bottom-origin on macOS!).
    return {
      vp_x: Math.round(r.left + r.width * 0.5),
      vp_y: Math.round(r.top + r.height * 0.5),
      vp_w: window.innerWidth,
      vp_h: window.innerHeight,
    };
  }

  function inspectDom(selector) {
    const target = resolveScrollTarget(selector || 'auto');
    const se = document.scrollingElement || document.documentElement;
    const main = document.getElementById('app-shell-scroll');
    const glow = document.querySelector('[data-app-shell-glow]');
    const allEls = document.querySelectorAll('*');
    let fixedAtt = 0, backdropBlur = 0, stickyEls = 0, boxShadows = 0, overflowHiddenTall = 0, dragRegions = 0;
    const tallOverflowSamples = [];
    const stickySamples = [];
    const blurSamples = [];
    for (const el of allEls) {
      const cs = getComputedStyle(el);
      if (cs.backgroundAttachment && cs.backgroundAttachment.includes('fixed')) fixedAtt++;
      if ((cs.backdropFilter && cs.backdropFilter !== 'none') || (cs.webkitBackdropFilter && cs.webkitBackdropFilter !== 'none')) {
        backdropBlur++;
        if (blurSamples.length < 4) blurSamples.push({ tag: el.tagName, cls: (el.className || '').toString().slice(0, 70) });
      }
      if (cs.position === 'sticky') {
        stickyEls++;
        if (stickySamples.length < 4) stickySamples.push({ tag: el.tagName, cls: (el.className || '').toString().slice(0, 70) });
      }
      if (cs.boxShadow && cs.boxShadow !== 'none') boxShadows++;
      if (el.hasAttribute('data-tauri-drag-region')) dragRegions++;
      if ((cs.overflow === 'hidden' || cs.overflowY === 'hidden') && el.getBoundingClientRect().height > 600) {
        overflowHiddenTall++;
        if (tallOverflowSamples.length < 4) {
          tallOverflowSamples.push({ tag: el.tagName, h: Math.round(el.getBoundingClientRect().height), cls: (el.className || '').toString().slice(0, 80) });
        }
      }
    }
    const htmlCs = getComputedStyle(document.documentElement);
    const bodyCs = getComputedStyle(document.body);
    const center = screenCenterFor(target);
    const hitStack = (document.elementsFromPoint(center.vp_x, center.vp_y) || []).slice(0, 6).map((el) => {
      const cs = getComputedStyle(el);
      return {
        tag: el.tagName,
        id: el.id || null,
        pos: cs.position,
        ovY: cs.overflowY,
        drag: el.hasAttribute('data-tauri-drag-region'),
        cls: (el.className || '').toString().slice(0, 60),
      };
    });
    return {
      pathname: location.pathname + location.search,
      theme: document.documentElement.getAttribute('data-theme') || 'system',
      visibility: document.visibilityState,
      has_focus: document.hasFocus(),
      viewport: {
        width: window.innerWidth, height: window.innerHeight,
        outerWidth: window.outerWidth, outerHeight: window.outerHeight,
        screenX: window.screenX, screenY: window.screenY, dpr: window.devicePixelRatio,
      },
      resolved_scroll_target: target.selector,
      max_scroll_y: Math.round(maxScrollY(target)),
      doc_scroll_height: se ? Math.round(se.scrollHeight) : null,
      html_overflow_y: htmlCs.overflowY,
      body_overflow_y: bodyCs.overflowY,
      html_overscroll: htmlCs.overscrollBehaviorY,
      body_overscroll: bodyCs.overscrollBehaviorY,
      main_overflow_y: main ? getComputedStyle(main).overflowY : null,
      main_scroll_h: main ? Math.round(main.scrollHeight) : null,
      glow_present: Boolean(glow),
      glow_display: glow ? getComputedStyle(glow).display : null,
      dom_nodes: allEls.length,
      svg_nodes: document.querySelectorAll('svg').length,
      hit_stack_at_center: hitStack,
      css_counts: {
        fixed_attachment: fixedAtt,
        backdrop_blur: backdropBlur,
        backdrop_blur_samples: blurSamples,
        sticky: stickyEls,
        sticky_samples: stickySamples,
        box_shadow: boxShadows,
        drag_regions: dragRegions,
        overflow_hidden_tall: overflowHiddenTall,
        tall_overflow_samples: tallOverflowSamples,
      },
    };
  }

  function applyAblation(mode) {
    const old = document.getElementById('__perf_diag_ablation');
    if (old) old.remove();
    if (!mode || mode === 'stock') return;
    const st = document.createElement('style');
    st.id = '__perf_diag_ablation';
    if (mode === 'glow_off') {
      st.textContent = '[data-app-shell-glow] { display: none !important; }';
    } else if (mode === 'inner_main_scroller') {
      st.textContent = `
        html, body { overflow: hidden !important; height: 100vh !important; }
        main#app-shell-scroll {
          height: 100vh !important;
          min-height: 0 !important;
          overflow-y: auto !important;
        }
      `;
    } else if (mode === 'no_drag_region') {
      st.textContent = '[data-tauri-drag-region] { display: none !important; pointer-events: none !important; }';
    } else if (mode === 'no_blur_sticky') {
      st.textContent = '* { backdrop-filter: none !important; -webkit-backdrop-filter: none !important; } [class*="sticky"] { position: static !important; }';
    } else if (mode === 'no_transition') {
      st.textContent = 'main, main * { transition: none !important; animation: none !important; }';
    } else if (mode === 'no_box_shadow') {
      st.textContent = 'main, main * { box-shadow: none !important; }';
    } else if (mode === 'no_hover_pointer') {
      st.textContent = 'main * { pointer-events: none !important; }';
    }
    document.head.appendChild(st);
  }

  async function postJson(path, body) {
    const resp = await origFetch(PROBE_URL + path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    return resp.json().catch(() => ({}));
  }

  async function runTrackpadWheel(selector, pattern, tag, wheelMode) {
    const target = resolveScrollTarget(selector || 'auto');
    if (pattern === 'overscroll_top') {
      writeScrollY(target, 0);
    } else {
      writeScrollY(target, 0);
    }
    await nextFrame();
    await nextFrame();
    const maxY = maxScrollY(target);
    if (maxY < 60 && pattern !== 'overscroll_top') {
      return { error: 'insufficient_scroll_range', resolved_selector: target.selector, max_scroll_y: Math.round(maxY) };
    }

    const center = screenCenterFor(target);
    const deltas = [];
    let running = true;
    let prevTs = null;
    let minY = readScrollY(target);
    let maxSeenY = minY;
    const startY = minY;

    let wheelEvents = 0;
    let defaultPrevented = 0;
    let wheelDeltaYSum = 0;
    let wheelDeltaYAbsSum = 0;
    let firstWheelTs = null;
    let firstScrollTs = null;
    let scrollEvents = 0;
    const wheelTargets = {};

    // Track both capture (sees every wheel) and bubble (sees defaultPrevented after page listeners!)
    const onWheelBubble = (e) => {
      wheelEvents += 1;
      if (firstWheelTs === null) firstWheelTs = performance.now();
      if (e.defaultPrevented) defaultPrevented += 1;
      wheelDeltaYSum += e.deltaY;
      wheelDeltaYAbsSum += Math.abs(e.deltaY);
      const tname = e.target && e.target.tagName ? e.target.tagName : 'OTHER';
      wheelTargets[tname] = (wheelTargets[tname] || 0) + 1;
    };
    const evTarget = target.kind === 'window' ? window : target.el;
    const onScroll = () => {
      scrollEvents += 1;
      const cur = readScrollY(target);
      if (firstScrollTs === null && cur !== startY) firstScrollTs = performance.now();
      if (cur < minY) minY = cur;
      if (cur > maxSeenY) maxSeenY = cur;
    };

    window.addEventListener('wheel', onWheelBubble, { passive: true, capture: false });
    evTarget.addEventListener('scroll', onScroll, { passive: true });
    // Also listen on window if target is an inner scroller, to detect scroll leakage!
    let leakedWindowScrolls = 0;
    const onWinLeak = () => { leakedWindowScrolls += 1; };
    if (target.kind !== 'window') window.addEventListener('scroll', onWinLeak, { passive: true });

    const ltStart = longTasks.length;
    function rafLoop(ts) {
      if (prevTs !== null) deltas.push(ts - prevTs);
      prevTs = ts;
      const cur = readScrollY(target);
      if (cur < minY) minY = cur;
      if (cur > maxSeenY) maxSeenY = cur;
      if (running) requestAnimationFrame(rafLoop);
    }
    requestAnimationFrame(rafLoop);

    const markerResp = await postJson('/marker', {
      event: 'trackpad_run',
      pattern,
      tag,
      mode: wheelMode || 'continuous_phased',
      vp_center: center,
    });
    // Allow momentum/rubber-band settle frames
    await sleep(300);
    running = false;
    await nextFrame();

    window.removeEventListener('wheel', onWheelBubble, false);
    evTarget.removeEventListener('scroll', onScroll);
    if (target.kind !== 'window') window.removeEventListener('scroll', onWinLeak);

    const endY = readScrollY(target);
    const actualDeltaY = endY - startY;
    const effRatio = Math.abs(wheelDeltaYSum) > 20 ? Math.round((actualDeltaY / wheelDeltaYSum) * 1000) / 1000 : null;
    const firstScrollLatencyMs =
      firstWheelTs !== null && firstScrollTs !== null ? Math.round((firstScrollTs - firstWheelTs) * 100) / 100 : null;

    return summarizeDeltas(deltas, {
      scroll_kind: 'trackpad_cgevent',
      pattern,
      resolved_selector: target.selector,
      max_scroll_y: Math.round(maxY),
      start_y: Math.round(startY),
      end_y: Math.round(endY),
      min_y: Math.round(minY * 10) / 10,
      max_seen_y: Math.round(maxSeenY * 10) / 10,
      overscroll_top_px: minY < 0 ? Math.round(minY * 10) / 10 : 0,
      wheel_events: wheelEvents,
      scroll_events: scrollEvents,
      default_prevented: defaultPrevented,
      wheel_delta_y_sum: Math.round(wheelDeltaYSum * 10) / 10,
      wheel_delta_y_abs_sum: Math.round(wheelDeltaYAbsSum * 10) / 10,
      actual_scroll_delta_y: Math.round(actualDeltaY * 10) / 10,
      scroll_efficiency_ratio: effRatio,
      wheel_to_first_scroll_ms: firstScrollLatencyMs,
      leaked_window_scrolls: target.kind === 'window' ? null : leakedWindowScrolls,
      wheel_targets: wheelTargets,
      center,
      long_tasks: longTasks.slice(ltStart),
      host_metrics: markerResp,
    });
  }

  async function runRafScroll(selector, durationMs, stepPx, tag) {
    const target = resolveScrollTarget(selector || 'auto');
    writeScrollY(target, 0);
    await nextFrame();
    await nextFrame();
    const maxY = maxScrollY(target);
    if (maxY < 60) {
      return { error: 'insufficient_scroll_range', resolved_selector: target.selector, max_scroll_y: Math.round(maxY) };
    }
    const deltas = [];
    let scrollEvents = 0;
    const evTarget = target.kind === 'window' ? window : target.el;
    const onScroll = () => { scrollEvents += 1; };
    evTarget.addEventListener('scroll', onScroll, { passive: true });

    const ltStart = longTasks.length;
    await postJson('/marker', { event: 'scroll_start', kind: 'raf', tag, duration_ms: durationMs });

    let y = 0, dir = 1, prevTs = null;
    const startWall = performance.now();
    await new Promise((resolve) => {
      function tick(ts) {
        if (prevTs !== null) deltas.push(ts - prevTs);
        prevTs = ts;
        y += dir * stepPx;
        if (y >= maxY) { y = maxY; dir = -1; }
        else if (y <= 0) { y = 0; dir = 1; }
        writeScrollY(target, y);
        if (performance.now() - startWall >= durationMs) { resolve(); return; }
        requestAnimationFrame(tick);
      }
      requestAnimationFrame(tick);
    });

    evTarget.removeEventListener('scroll', onScroll);
    const markerResp = await postJson('/marker', { event: 'scroll_end', kind: 'raf', tag });
    return summarizeDeltas(deltas, {
      scroll_kind: 'raf',
      resolved_selector: target.selector,
      max_scroll_y: Math.round(maxY),
      scroll_events: scrollEvents,
      long_tasks: longTasks.slice(ltStart),
      host_metrics: markerResp,
    });
  }

  async function handleCommand(cmd) {
    if (cmd.action === 'set_theme') {
      const want = cmd.theme === 'dark' ? 'dark' : 'light';
      document.documentElement.setAttribute('data-theme', want);
      document.documentElement.classList.toggle('dark', want === 'dark');
      try { localStorage.setItem('avibe-theme', want); } catch (_) {}
      await nextFrame(); await nextFrame(); await sleep(200);
      return { page: inspectDom(cmd.selector || 'auto') };
    }
    if (cmd.action === 'apply_ablation') {
      applyAblation(cmd.mode || 'stock');
      await nextFrame(); await nextFrame(); await sleep(150);
      return { page: inspectDom(cmd.selector || 'auto') };
    }
    if (cmd.action === 'navigate') {
      applyAblation('stock');
      window.history.pushState({}, '', cmd.url);
      window.dispatchEvent(new PopStateEvent('popstate'));
      await sleep(cmd.settle_ms || 1800);
      if (cmd.url === '/inbox') {
        const allTab = document.querySelector('[data-inbox-filter="all"]');
        if (allTab) {
          allTab.click();
          await sleep(1000);
        }
        // Load remaining pages so /inbox has 200 live rows!
        for (let page = 0; page < 5; page++) {
          const cur = document.querySelectorAll('[data-inbox-session-id]').length;
          if (cur >= 180) break;
          const loadMore = Array.from(document.querySelectorAll('main button')).find(
            (b) => !b.disabled && !b.dataset.inboxControl && !b.dataset.inboxFilter && !b.closest('[data-inbox-session-id]') && /更多|more|load/i.test(b.textContent || '')
          );
          if (!loadMore) break;
          loadMore.click();
          await sleep(700);
        }
      }
      await nextFrame(); await nextFrame();
      return { page: inspectDom(cmd.selector || 'auto') };
    }
    if (cmd.action === 'move_cursor') {
      const target = resolveScrollTarget(cmd.selector || 'auto');
      const center = screenCenterFor(target);
      return await postJson('/marker', {
        event: 'trackpad_run',
        pattern: cmd.where === 'outside' ? 'move_outside' : 'move_inside',
        tag: 'cursor_move',
        mode: 'continuous_phased',
        vp_center: center,
      });
    }
    if (cmd.action === 'trackpad') {
      return await runTrackpadWheel(cmd.selector || 'auto', cmd.pattern || 'steps_momentum', cmd.tag || 'tp', cmd.mode || 'continuous_phased');
    }
    if (cmd.action === 'scroll_raf') {
      return await runRafScroll(cmd.selector || 'auto', cmd.duration_ms || 3000, cmd.step_px || 48, cmd.tag || 'raf');
    }
    if (cmd.action === 'sidebar_arrow_probe') {
      const link = document.querySelector(`a[href="${cmd.href || '/skills'}"]`);
      if (!link) return { error: 'sidebar_link_not_found:' + (cmd.href || '/skills') };
      link.focus();
      link.click();
      await sleep(1600);
      await nextFrame(); await nextFrame();
      const target = resolveScrollTarget('auto');
      writeScrollY(target, 0);
      await nextFrame(); await nextFrame();
      const describeEl = (el) => el ? `${el.tagName}${el.id ? '#' + el.id : ''}${el.getAttribute('href') ? '[href=' + el.getAttribute('href') + ']' : ''}` : 'none';
      const y0 = readScrollY(target);
      const active0 = describeEl(document.activeElement);
      await postJson('/marker', { event: 'press_arrow_down' });
      await sleep(300); await nextFrame();
      const y1 = readScrollY(target);
      const active1 = describeEl(document.activeElement);
      await postJson('/marker', { event: 'press_arrow_down' });
      await sleep(300); await nextFrame();
      const y2 = readScrollY(target);
      const active2 = describeEl(document.activeElement);
      return {
        href: cmd.href || '/skills',
        resolved_selector: target.selector,
        max_scroll_y: Math.round(maxScrollY(target)),
        y0: Math.round(y0),
        y1: Math.round(y1),
        y2: Math.round(y2),
        arrow1_delta_y: Math.round(y1 - y0),
        arrow2_delta_y: Math.round(y2 - y1),
        active0,
        active1,
        active2,
      };
    }
    if (cmd.action === 'working_eyes_probe') {
      const durationMs = Math.max(5000, Number(cmd.duration_ms || 300000));
      const requireTurning = Boolean(cmd.require_turning);
      // Wait up to 8s for [data-eyes] [data-drawing] to hydrate and settle
      let eyesEl = null;
      for (let w = 0; w < 16; w += 1) {
        await sleep(500);
        await nextFrame();
        eyesEl = document.querySelector('[data-eyes] [data-drawing]');
        if (eyesEl) break;
      }
      const getEyesEl = () => document.querySelector('[data-eyes] [data-drawing]');
      eyesEl = getEyesEl();
      const rect = eyesEl ? eyesEl.getBoundingClientRect() : null;
      const inViewport = Boolean(rect && rect.width > 0 && rect.height > 0 && rect.top >= 0 && rect.bottom <= window.innerHeight);
      const workingBubble = Boolean(document.querySelector('[data-transcript-working], [data-working-bubble], [data-working="true"], [data-working=""]'));
      const msgIds = Array.from(document.querySelectorAll('[data-message-id]')).map((el) => el.getAttribute('data-message-id'));
      const animStart = typeof document.getAnimations === 'function' ? document.getAnimations().length : -1;
      const domStart = document.getElementsByTagName('*').length;
      const reducedMotion = Boolean(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
      let ioIntersecting = null;
      if (eyesEl && typeof IntersectionObserver !== 'undefined') {
        ioIntersecting = await new Promise((resolve) => {
          let done = false;
          const ob = new IntersectionObserver((entries) => {
            if (done) return;
            done = true;
            ob.disconnect();
            const e = entries[entries.length - 1];
            resolve({ isIntersecting: e.isIntersecting, ratio: e.intersectionRatio });
          });
          ob.observe(eyesEl);
          setTimeout(() => { if (!done) { done = true; ob.disconnect(); resolve({ timeout: true }); } }, 1500);
        });
      }
      let reactMarksProps = null;
      try {
        const pillEl = document.querySelector('[data-message-marks]');
        const fk = pillEl ? Object.keys(pillEl).find((k) => k.startsWith('__reactFiber$')) : null;
        let f = fk ? pillEl[fk] : null;
        for (let hop = 0; hop < 8 && f; hop += 1) {
          const p = f.memoizedProps;
          if (p && ('seen' in p || 'atWork' in p || 'taken' in p)) {
            reactMarksProps = {
              name: f.type && (f.type.displayName || f.type.name || String(f.type)),
              seen: p.seen,
              taken: p.taken,
              atWork: p.atWork,
              read: p.read,
              own: p.own,
            };
            break;
          }
          f = f.return;
        }
      } catch (e) {
        reactMarksProps = { err: String(e) };
      }
      const diag = {
        pathname: location.pathname,
        message_ids: msgIds,
        eyes_present_start: Boolean(eyesEl),
        eyes_in_viewport: inViewport,
        working_bubble_present: workingBubble,
        reduced_motion: reducedMotion,
        document_hidden: document.hidden,
        visibility_state: document.visibilityState,
        io: ioIntersecting,
        eyes_offset_w: eyesEl ? eyesEl.offsetWidth : 0,
        eyes_rect: rect ? { x: Math.round(rect.x), y: Math.round(rect.y), w: Math.round(rect.width), h: Math.round(rect.height) } : null,
        react_marks_props: reactMarksProps,
        animations_start: animStart,
        dom_nodes_start: domStart,
      };
      if (!eyesEl || !inViewport || !workingBubble) {
        return {
          error: !eyesEl ? 'eyes_not_rendered' : (!inViewport ? 'eyes_out_of_viewport' : 'working_bubble_not_rendered'),
          ...diag,
        };
      }
      let activations = 0;
      let wasPlaying = Boolean(eyesEl.dataset.playing !== undefined);
      if (wasPlaying) activations += 1;
      const mo = new MutationObserver(() => {
        const el = getEyesEl();
        const nowPlaying = Boolean(el && el.dataset.playing !== undefined);
        if (nowPlaying && !wasPlaying) activations += 1;
        wasPlaying = nowPlaying;
      });
      mo.observe(document.body, { subtree: true, childList: true, attributes: true, attributeFilter: ['data-playing'] });
      let animMax = animStart;
      const t0 = performance.now();
      while (performance.now() - t0 < durationMs) {
        await sleep(Math.min(5000, Math.max(200, durationMs - (performance.now() - t0))));
        if (typeof document.getAnimations === 'function') {
          animMax = Math.max(animMax, document.getAnimations().length);
        }
        if (requireTurning && performance.now() - t0 >= 22000 && activations === 0) {
          mo.disconnect();
          return {
            error: 'eyes_never_turned_within_22s',
            elapsed_ms: Math.round(performance.now() - t0),
            playing_activations: activations,
            animations_max: animMax,
            ...diag,
          };
        }
      }
      mo.disconnect();
      const eyesEnd = getEyesEl();
      return {
        duration_ms: Math.round(performance.now() - t0),
        ...diag,
        eyes_present_end: Boolean(eyesEnd),
        playing_activations: activations,
        animations_max: animMax,
        animations_end: typeof document.getAnimations === 'function' ? document.getAnimations().length : -1,
        dom_nodes_end: document.getElementsByTagName('*').length,
      };
    }
    return { error: 'unknown_action:' + cmd.action };
  }

  async function startLoop() {
    let accepted = false;
    for (let i = 0; i < 40; i++) {
      try {
        const r = await postJson('/ready', {
          probe_id: PROBE_ID,
          ua: navigator.userAgent,
          page: inspectDom('auto'),
        });
        if (r && r.accepted) { accepted = true; break; }
        if (r && r.accepted === false) return;
      } catch (_) {}
      await sleep(500);
    }
    if (!accepted) return;

    while (true) {
      try {
        const r = await origFetch(PROBE_URL + '/command?probe_id=' + encodeURIComponent(PROBE_ID));
        const cmd = await r.json();
        if (!cmd || cmd.action === 'idle') continue;
        if (cmd.action === 'done') return;
        let out;
        try { out = await handleCommand(cmd); }
        catch (err) { out = { error: String(err && err.stack ? err.stack : err) }; }
        await postJson('/result', { id: cmd.id, ok: !out.error, result: out, error: out.error || null });
      } catch (_) {
        await sleep(300);
      }
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => { setTimeout(startLoop, 600); });
  } else {
    setTimeout(startLoop, 600);
  }
})();
""".replace("__PROBE_URL__", json.dumps(probe_base_url))


class DiagControllerServer(base.ProbeControllerServer):
    """Extends ProbeControllerServer with synchronous trackpad_run + sample capture."""

    def __init__(self, *, evidence_dir: Path, sample_tags: set[str], get_tracked_pids: Any) -> None:
        super().__init__(evidence_dir=evidence_dir, sample_tags=sample_tags, get_tracked_pids=get_tracked_pids)
        self._tp = TrackpadWheelSender()
        self.win_rect: dict[str, float] = {"x": 30.0, "y": 30.0, "w": 1360.0, "h": 700.0}

    def _handle_marker(self, body: dict[str, Any]) -> dict[str, Any]:
        ev = str(body.get("event") or "")
        if ev == "press_arrow_down":
            cp = subprocess.run(
                [
                    "/usr/bin/osascript",
                    "-e", 'tell application id "bot.avibe.desktop" to activate',
                    "-e", 'tell application "System Events" to tell process "Avibe" to key code 125',
                ],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            return {"rc": cp.returncode, "err": (cp.stderr or "").strip()[:120]}
        if ev != "trackpad_run":
            return super()._handle_marker(body)

        tag = str(body.get("tag") or "tp")
        pattern = str(body.get("pattern") or "steps_momentum")
        mode = str(body.get("mode") or "continuous_phased")
        vp_c = body.get("vp_center") or {}
        vp_x = float(vp_c.get("vp_x") or 700)
        vp_y = float(vp_c.get("vp_y") or 340)
        vp_h = float(vp_c.get("vp_h") or self.win_rect["h"])
        chrome_y = max(0.0, self.win_rect["h"] - vp_h)
        sx = self.win_rect["x"] + vp_x
        sy = self.win_rect["y"] + chrome_y + vp_y
        if pattern == "move_inside":
            self._tp._move(_CGPoint(sx, sy))
            time.sleep(0.08)
            return {"pattern": pattern, "target": {"x": round(sx, 1), "y": round(sy, 1)}}
        if pattern == "move_outside":
            self._tp._move(_CGPoint(4.0, 4.0))
            time.sleep(0.08)
            return {"pattern": pattern, "target": {"x": 4.0, "y": 4.0}}
        pids0 = self.get_tracked_pids()
        snap0 = base._snapshot_cpu_rss(pids0)
        t0 = time.monotonic()

        sample_procs: list[tuple[str, Path, subprocess.Popen[str]]] = []
        if tag in self.sample_tags:
            for role in ("webcontent", "gpu", "app"):
                role_pids = pids0.get(role) or []
                if not role_pids:
                    continue
                def _rss_of(p: int) -> int:
                    try:
                        return int(psutil.Process(p).memory_info().rss)
                    except Exception:
                        return 0
                target_pid = max(role_pids, key=_rss_of)
                out_path = self.evidence_dir / f"sample-{tag}-{role}.txt"
                try:
                    p = subprocess.Popen(
                        ["/usr/bin/sample", str(target_pid), "2", "1", "-mayDie", "-file", str(out_path)],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    sample_procs.append((role, out_path, p))
                except Exception as exc:
                    _log(f"sample spawn failed ({tag}/{role}): {exc!r}")

        wheel_info = self._tp.send_gesture(
            x=sx,
            y=sy,
            pattern=pattern,
            mode=mode,
        )
        t1 = time.monotonic()
        pids1 = self.get_tracked_pids()
        merged_pids = {
            role: sorted(set(pids0.get(role, [])) | set(pids1.get(role, [])))
            for role in set(pids0) | set(pids1)
        }
        snap1 = base._snapshot_cpu_rss(merged_pids)
        cpu_diff = base._diff_cpu_rss(snap0, snap1, max(0.05, t1 - t0))

        samples: dict[str, Any] = {}
        for role, out_path, proc in sample_procs:
            try:
                _, err = proc.communicate(timeout=15.0)
                samples[role] = {
                    "rc": proc.returncode,
                    "file": out_path.name,
                    "summary": base._summarize_sample_file(out_path) if proc.returncode == 0 else None,
                    "stderr_tail": (err or "").strip()[-160:],
                }
            except Exception as exc:
                proc.kill()
                samples[role] = {"error": repr(exc)}

        return {"cpu_rss": cpu_diff, "wheel": wheel_info, **({"samples": samples} if samples else {})}


def _patch_src_tree_for_diag(
    *,
    src_root: Path,
    probe_port: int,
    ui_ref: str,
    fixtures_json_path: Path,
) -> dict[str, Any]:
    ui_server_path = src_root / "vibe" / "ui_server.py"
    ui_dist = src_root / "ui" / "dist"
    src = ui_server_path.read_text(encoding="utf-8")
    marker = "# __AVIBE_PERF_PROBE_PROXY__"
    if marker in src:
        src = src[: src.index(marker)]

    snippet = f"""
{marker}
_AVIBE_DIAG_FIXTURES_CACHE = None

def _load_diag_fixtures():
    global _AVIBE_DIAG_FIXTURES_CACHE
    if _AVIBE_DIAG_FIXTURES_CACHE is None:
        import json as _json
        with open({str(fixtures_json_path)!r}, "r", encoding="utf-8") as _f:
            _AVIBE_DIAG_FIXTURES_CACHE = _json.load(_f)
    return _AVIBE_DIAG_FIXTURES_CACHE

@app.middleware("http")
async def _avibe_perf_probe_proxy_mw(starlette_request, call_next):
    import json as _json
    from starlette.responses import JSONResponse as _JSONResp, Response as _StarletteResp
    path = starlette_request.url.path
    if path.startswith("/__perf_probe_api/"):
        import urllib.request as _ur
        sub = path[len("/__perf_probe_api"):]
        if starlette_request.url.query:
            sub += "?" + starlette_request.url.query
        target = "http://127.0.0.1:{probe_port}" + sub
        body_bytes = await starlette_request.body() if starlette_request.method == "POST" else None
        def _fwd():
            req = _ur.Request(
                target,
                data=body_bytes,
                method=starlette_request.method,
                headers={{"Content-Type": "application/json"}} if body_bytes is not None else {{}},
            )
            opener = _ur.build_opener(_ur.ProxyHandler({{}}))
            with opener.open(req, timeout=30) as resp:
                return resp.status, resp.read(), resp.headers.get("Content-Type", "application/json")
        st, data, ct = await asyncio.to_thread(_fwd)
        return _StarletteResp(content=data, status_code=st, media_type=ct, headers={{"Cache-Control": "no-store"}})

    fx = _load_diag_fixtures()
    if starlette_request.method == "GET":
        if path == "/api/bots":
            return _JSONResp(fx["bots"], headers={{"Cache-Control": "no-store"}})
        if path.startswith("/api/bots/") and path.endswith("/card"):
            handle = path[len("/api/bots/"):-len("/card")]
            return _JSONResp(fx["cards"].get(handle, fx["cards"]["product"]), headers={{"Cache-Control": "no-store"}})
        if path == "/api/topic-list/page":
            qs = starlette_request.query_params
            if qs.get("partner"):
                rows = fx["topics_all"]
                if qs.get("cursor") == "page2":
                    return _JSONResp({{"rows": rows[3:], "next": None, "total": len(rows)}})
                return _JSONResp({{"rows": rows[:3], "next": "page2", "total": len(rows)}})
        if path == "/api/harness/waits/counts":
            return _JSONResp(fx["waits_counts"], headers={{"Cache-Control": "no-store"}})
        if path == "/api/mail/friends":
            return _JSONResp(fx["friends"], headers={{"Cache-Control": "no-store"}})
        if path == "/api/mail/friends/count":
            return _JSONResp(fx["friends_count"], headers={{"Cache-Control": "no-store"}})
        if path == "/api/mail/mailboxes":
            return _JSONResp(fx["mailboxes"], headers={{"Cache-Control": "no-store"}})
        if path == "/api/mail/threads":
            return _JSONResp({{"available": True, "threads": fx["threads"], "more": False, "tabs": {{"strangers": True}}, "of": None}}, headers={{"Cache-Control": "no-store"}})
        if path == "/api/mail/threads/thread":
            return _JSONResp({{"available": True, "thread": fx["thread_001"]}}, headers={{"Cache-Control": "no-store"}})
        if path in ("/api/mail/quiet", "/api/mail/strangers"):
            return _JSONResp({{"available": True, "items": [], "more": False}}, headers={{"Cache-Control": "no-store"}})
        if path == "/api/mail/sending":
            return _JSONResp({{"available": True, "items": []}}, headers={{"Cache-Control": "no-store"}})
        if path == "/api/skills":
            return _JSONResp(fx["skills"], headers={{"Cache-Control": "no-store"}})
        if path == "/api/vault/secrets":
            return _JSONResp(fx["vault_secrets"], headers={{"Cache-Control": "no-store"}})
        if path == "/api/vault/grants":
            return _JSONResp(fx["vault_grants"], headers={{"Cache-Control": "no-store"}})
        if path == "/api/vault/requests":
            return _JSONResp(fx["vault_requests"], headers={{"Cache-Control": "no-store"}})
        if path == "/api/agents":
            return _JSONResp(fx["agents"], headers={{"Cache-Control": "no-store"}})
        if path == "/api/models/bots":
            return _JSONResp(fx["models_bots"], headers={{"Cache-Control": "no-store"}})
        if path == "/api/models/quota":
            return _JSONResp(fx["models_quota"], headers={{"Cache-Control": "no-store"}})
        if path == "/api/models/balance":
            return _JSONResp(fx["models_balance"], headers={{"Cache-Control": "no-store"}})
    elif starlette_request.method == "POST" and path == "/api/mail/threads/seen":
        return _JSONResp({{"ok": True}})

    resp = await call_next(starlette_request)
    if starlette_request.method == "GET" and path in (
        "/api/session",
        "/api/sessions/ses_working_eyes/bootstrap",
        "/api/sessions/ses_working_eyes/turn-state",
    ) and resp.status_code == 200:
        import gzip as _gzip
        chunks = []
        async for chunk in resp.body_iterator:
            chunks.append(chunk)
        raw = b"".join(chunks)
        hdrs = dict(resp.headers)
        enc = str(hdrs.get("content-encoding") or hdrs.get("Content-Encoding") or "").lower()
        if "gzip" in enc and raw[:2] == b"\\x1f\\x8b":
            raw = _gzip.decompress(raw)
            for k in list(hdrs.keys()):
                if k.lower() == "content-encoding":
                    hdrs.pop(k, None)
        try:
            obj = _json.loads(raw.decode("utf-8"))
            if isinstance(obj, dict):
                if path == "/api/session":
                    obj["letters"] = True
                    exps = obj.get("experiments")
                    if not isinstance(exps, dict):
                        exps = {{}}
                    exps["topic_list"] = True
                    obj["experiments"] = exps
                elif path == "/api/sessions/ses_working_eyes/bootstrap":
                    if isinstance(obj.get("session"), dict):
                        obj["session"]["agent_status"] = "running"
                    ts = obj.get("turn_state")
                    if not isinstance(ts, dict):
                        ts = {{}}
                    ts["foreground"] = "running"
                    ts["in_flight"] = True
                    obj["turn_state"] = ts
                elif path == "/api/sessions/ses_working_eyes/turn-state":
                    obj["foreground"] = "running"
                    obj["in_flight"] = True
                raw = _json.dumps(obj).encode("utf-8")
        except Exception:
            pass
        for k in list(hdrs.keys()):
            if k.lower() == "content-length":
                hdrs.pop(k, None)
        return _StarletteResp(content=raw, status_code=resp.status_code, headers=hdrs, media_type="application/json")
    return resp
"""
    ui_server_path.write_text(src + snippet, encoding="utf-8")
    for br in (ui_dist / "index.html.br", ui_dist / "index.html.gz"):
        if br.exists():
            br.unlink()
    (ui_dist / "__perf_probe.js").write_text(_build_diag_probe_js("/__perf_probe_api"), encoding="utf-8")
    index_path = ui_dist / "index.html"
    html = index_path.read_text(encoding="utf-8")
    tag = f'<script src="/__perf_probe.js?ref={ui_ref[:10]}"></script>'
    if "__perf_probe.js" not in html:
        html = html.replace("<head>", f"<head>\n    {tag}", 1) if "<head>" in html else (tag + "\n" + html)
        index_path.write_text(html, encoding="utf-8")
    return {"src_root": str(src_root), "ui_dist": str(ui_dist), "ui_ref": ui_ref}


def _foreground_and_size_window() -> dict[str, Any]:
    cp = subprocess.run(
        [
            "/usr/bin/osascript",
            "-e", 'tell application id "bot.avibe.desktop" to reopen',
            "-e", 'tell application id "bot.avibe.desktop" to activate',
            "-e", 'delay 0.5',
            "-e",
            'tell application "System Events" to tell process "Avibe" to '
            'if (count of windows) > 0 then set {position of window 1, size of window 1} to {{30, 30}, {1360, 860}}',
            "-e", 'delay 0.3',
            "-e",
            'tell application "System Events" to tell process "Avibe" to '
            'if (count of windows) > 0 then return {position of window 1, size of window 1}',
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    time.sleep(0.8)
    nums = [float(x.strip()) for x in cp.stdout.replace("{", "").replace("}", "").split(",") if x.strip().lstrip("-").isdigit()]
    rect = {"x": nums[0], "y": nums[1], "w": nums[2], "h": nums[3]} if len(nums) >= 4 else {"x": 30.0, "y": 30.0, "w": 1360.0, "h": 700.0}
    return {"rc": cp.returncode, "out": cp.stdout.strip(), "err": cp.stderr.strip()[:200], "rect": rect}


def _snapshot_rusage_v4(pids: dict[str, list[int]]) -> dict[str, dict[int, dict[str, int]]]:
    """Read macOS proc_pid_rusage(RUSAGE_INFO_V4) wakeups, physical footprint, and energy per PID."""
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    rusage = lib.proc_pid_rusage
    rusage.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
    rusage.restype = ctypes.c_int
    buf_type = ctypes.c_uint64 * 37
    out: dict[str, dict[int, dict[str, int]]] = {}
    for role, plist in pids.items():
        rmap: dict[int, dict[str, int]] = {}
        for pid in plist:
            buf = buf_type()
            if rusage(int(pid), 4, ctypes.byref(buf)) == 0:
                rmap[int(pid)] = {
                    "pkg_idle_wkups": int(buf[4]),
                    "interrupt_wkups": int(buf[5]),
                    "phys_footprint": int(buf[9]),
                    "billed_energy": int(buf[34]),
                }
        out[role] = rmap
    return out


def _measure_working_eyes_cost(
    ctrl: DiagControllerServer,
    *,
    get_tracked_pids: Any,
    duration_s: int,
    label: str,
    require_turning: bool = False,
) -> dict[str, Any]:
    ctrl.run_cmd("set_theme", theme="light")
    ctrl.run_cmd("navigate", url="/chat/ses_working_eyes", selector="chat_auto", settle_ms=3000)
    time.sleep(3.0)
    pids_before = get_tracked_pids()
    cpu_before = base._snapshot_cpu_rss(pids_before)
    ru_before = _snapshot_rusage_v4(pids_before)
    t0 = time.monotonic()
    dom_probe = ctrl.run_cmd(
        "working_eyes_probe",
        duration_ms=int(duration_s * 1000),
        require_turning=require_turning,
        timeout=float(duration_s + 90),
    )
    wall_s = max(time.monotonic() - t0, 0.1)
    pids_after = get_tracked_pids()
    cpu_after = base._snapshot_cpu_rss(pids_after)
    ru_after = _snapshot_rusage_v4(pids_after)
    cpu_diff = base._diff_cpu_rss(cpu_before, cpu_after, wall_s)
    rusage_diff: dict[str, Any] = {}
    for role in sorted(set(ru_before) | set(ru_after)):
        pkg_d = intr_d = energy_d = 0
        fp_start = fp_end = 0
        for pid, a in ru_after.get(role, {}).items():
            fp_end += a["phys_footprint"]
            b = ru_before.get(role, {}).get(pid)
            if b:
                fp_start += b["phys_footprint"]
                pkg_d += max(0, a["pkg_idle_wkups"] - b["pkg_idle_wkups"])
                intr_d += max(0, a["interrupt_wkups"] - b["interrupt_wkups"])
                energy_d += max(0, a["billed_energy"] - b["billed_energy"])
        rusage_diff[role] = {
            "pkg_idle_wkups": pkg_d,
            "pkg_idle_wkups_per_s": round(pkg_d / wall_s, 3),
            "interrupt_wkups": intr_d,
            "interrupt_wkups_per_s": round(intr_d / wall_s, 3),
            "phys_footprint_start_mib": round(fp_start / (1024 * 1024), 2),
            "phys_footprint_end_mib": round(fp_end / (1024 * 1024), 2),
            "phys_footprint_delta_mib": round((fp_end - fp_start) / (1024 * 1024), 2),
            "billed_energy_delta": energy_d,
        }
    out = {"label": label, "wall_s": round(wall_s, 2), "dom": dom_probe, "cpu_rss": cpu_diff, "rusage": rusage_diff}
    wc_cpu = (cpu_diff.get("webcontent") or {}).get("cpu_pct")
    gpu_cpu = (cpu_diff.get("gpu") or {}).get("cpu_pct")
    wc_wk = (rusage_diff.get("webcontent") or {}).get("pkg_idle_wkups_per_s")
    gpu_wk = (rusage_diff.get("gpu") or {}).get("pkg_idle_wkups_per_s")
    _log(
        f"[working_eyes_5m {label}] wall={round(wall_s,1)}s dom={json.dumps(dom_probe, ensure_ascii=False)} "
        f"WC={wc_cpu}%({wc_wk}wk/s) GPU={gpu_cpu}%({gpu_wk}wk/s)"
    )
    return out


def _measure_page(
    ctrl: DiagControllerServer,
    *,
    key: str,
    url: str,
    selector: str,
    themes: tuple[str, ...],
    wheel_mode: str,
) -> dict[str, Any]:
    ctrl.run_cmd("set_theme", theme="light")
    nav = ctrl.run_cmd("navigate", url=url, selector=selector, settle_ms=2200)
    page_info = nav.get("page") or {}
    _log(
        f"[{key}] url={url} target={page_info.get('resolved_scroll_target')} "
        f"maxY={page_info.get('max_scroll_y')} docH={page_info.get('doc_scroll_height')} "
        f"vp={page_info.get('viewport')} dom={page_info.get('dom_nodes')} svg={page_info.get('svg_nodes')} "
        f"css={page_info.get('css_counts')}"
    )
    res: dict[str, Any] = {"url": url, "page": page_info, "themes": {}}
    for theme in themes:
        ctrl.run_cmd("set_theme", theme=theme, selector=selector)
        tp_steps = ctrl.run_cmd("trackpad", selector=selector, pattern="steps_momentum", mode=wheel_mode, tag=f"{key}_{theme}_tp_steps")
        tp_rev = ctrl.run_cmd("trackpad", selector=selector, pattern="reversal", mode=wheel_mode, tag=f"{key}_{theme}_tp_rev")
        tp_over = ctrl.run_cmd("trackpad", selector=selector, pattern="overscroll_top", mode=wheel_mode, tag=f"{key}_{theme}_tp_over")
        raf_48 = ctrl.run_cmd("scroll_raf", selector=selector, duration_ms=2000, step_px=48, tag=f"{key}_{theme}_raf48")
        raf_160 = ctrl.run_cmd("scroll_raf", selector=selector, duration_ms=1500, step_px=160, tag=f"{key}_{theme}_raf160")
        res["themes"][theme] = {
            "trackpad_steps_momentum": tp_steps,
            "trackpad_reversal": tp_rev,
            "trackpad_overscroll_top": tp_over,
            "raf_smooth_48": raf_48,
            "raf_fast_160": raf_160,
        }
        wc = (tp_steps.get("host_metrics") or {}).get("cpu_rss", {}).get("webcontent", {}).get("cpu_pct")
        gpu = (tp_steps.get("host_metrics") or {}).get("cpu_rss", {}).get("gpu", {}).get("cpu_pct")
        app_c = (tp_steps.get("host_metrics") or {}).get("cpu_rss", {}).get("app", {}).get("cpu_pct")
        _log(
            f"[{key} {theme}] target={tp_steps.get('resolved_selector')} leak={tp_steps.get('leaked_window_scrolls')} | "
            f"TP steps+mom: fps={tp_steps.get('fps')} p50={tp_steps.get('dt_p50_ms')}ms "
            f"p95={tp_steps.get('dt_p95_ms')}ms max={tp_steps.get('dt_max_ms')}ms >33={tp_steps.get('gt_33ms')} "
            f"wh={tp_steps.get('wheel_events')} sc={tp_steps.get('scroll_events')} prev={tp_steps.get('default_prevented')} "
            f"eff={tp_steps.get('scroll_efficiency_ratio')} lat={tp_steps.get('wheel_to_first_scroll_ms')}ms "
            f"over={tp_over.get('overscroll_top_px')}px WC={wc}% GPU={gpu}% APP={app_c}% | "
            f"TP rev: fps={tp_rev.get('fps')} sc={tp_rev.get('scroll_events')} maxSeen={tp_rev.get('max_seen_y')} endY={tp_rev.get('end_y')} | "
            f"rAF48={raf_48.get('fps')}fps(p95={raf_48.get('dt_p95_ms')}ms,max={raf_48.get('dt_max_ms')}ms,>33={raf_48.get('gt_33ms')},WC={((raf_48.get('host_metrics') or {}).get('cpu_rss') or {}).get('webcontent', {}).get('cpu_pct')}%) "
            f"rAF160={raf_160.get('fps')}fps(p95={raf_160.get('dt_p95_ms')}ms)"
        )
    return res


def main() -> int:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "wkwebview-7page-diag"
    shutil.rmtree(tmp, ignore_errors=True)
    case_root, dl_dir = tmp / "case", tmp / "dl"
    case_root.mkdir(parents=True, exist_ok=True)
    dl_dir.mkdir(parents=True, exist_ok=True)

    fixtures = _build_all_fixtures()
    fixtures_json_path = tmp / "diag-fixtures.json"
    fixtures_json_path.write_text(json.dumps(fixtures, ensure_ascii=False), encoding="utf-8")

    plan = gate.plan_self_update(PREV_TAG, APP_TAG)
    app_spec = plan["target"]
    home, avibe_home, desktop_env = gate._prepare_env(case_root, seed_workbench=False)
    base._seed_isolated_avault_machine_key(avibe_home)
    desktop_env["AVIBE_PORT"] = str(PORT)

    from config.v2_config import V2Config
    from core.services.settings import default_config

    cfg_path = avibe_home / "config" / "config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    prev_avibe_home = os.environ.get("AVIBE_HOME")
    os.environ["AVIBE_HOME"] = str(avibe_home)
    try:
        cfg = default_config()
        cfg.setup_completed = True
        cfg.platforms.enabled = []
        cfg.platforms.primary = "avibe"
        cfg.ui.setup_host = "127.0.0.1"
        cfg.ui.setup_port = PORT
        cfg.save(cfg_path)
        V2Config.load(cfg_path, recover=False)
    finally:
        if prev_avibe_home is None:
            os.environ.pop("AVIBE_HOME", None)
        else:
            os.environ["AVIBE_HOME"] = prev_avibe_home

    intel_smoke.PORT = PORT
    rc8.PORT = PORT
    gate.PORT = PORT

    owned_pids: set[int] = set()
    app_ref = gate._extract_signed_app(app_spec, dl_dir, case_root / "Applications", token=token)
    if APP_SHA256 and app_ref["dmg_sha256"] != APP_SHA256:
        raise TraceError(f"dmg_sha256_mismatch got={app_ref['dmg_sha256']} exp={APP_SHA256}")

    api = base.LoopbackApiClient(PORT)
    report: dict[str, Any] = {
        "schema_version": 1,
        "suite": "abilities_7page_trackpad_diag",
        "ok": False,
        "app_tag": APP_TAG,
        "app_pkg_version": app_spec.package_version,
        "app_dmg_sha256": app_ref["dmg_sha256"],
        "ui_ref": UI_REF,
        "error": None,
    }
    ctrl: DiagControllerServer | None = None
    relaunch_proc: subprocess.Popen[bytes] | None = None
    hydrated_python: Path | None = None

    try:
        _log(f"Phase 1: Hydrating signed {APP_TAG} ({app_spec.package_version})...")
        proc1 = gate._launch_and_hydrate(app_ref, desktop_env, case_root, owned_pids, "_hydrate")
        gate._wait_ipc_dependencies(partial(gate._local_request, ipc_setup=True))
        base._stop_app_and_runtime(case_root, proc1.pid, owned_pids)
        owned_pids.clear()

        long_chat_sid = _seed_inbox_and_long_chat_sqlite(avibe_home / "state" / "vibe.sqlite")
        _log(f"Seeded 200 inbox sessions + long chat {long_chat_sid} (120 messages) in SQLite.")

        sample_tags = {
            "agents_light_tp_steps",
            "contacts_partner_light_tp_steps",
            "contacts_partner_dark_tp_steps",
            "contacts_mail_list_light_tp_steps",
            "contacts_mail_list_dark_tp_steps",
            "skills_light_tp_steps",
            "vaults_light_tp_steps",
            "vaults_dark_tp_steps",
            "inbox_light_tp_steps",
            "chat_light_tp_steps",
            "ablation_vaults_glow_off_tp",
            "ablation_vaults_inner_main_tp",
            # Causal ablation hot-stall samples (captured DURING the actual 5-30fps stall!)
            "ca_skills_stock_raf",
            "ca_skills_stock_fast",
            "ca_skills_no_transition_raf",
            "ca_skills_no_box_shadow_raf",
            "ca_skills_inner_main_scroller_raf",
            "ca_vaults_stock_raf",
            "ca_vaults_no_box_shadow_raf",
            "ca_vaults_inner_main_scroller_raf",
            "ca_vaults_glow_off_raf",
            "ca_inbox_stock_raf",
            "ca_inbox_inner_main_scroller_raf",
            "ca_contacts_partner_stock_raf",
            "ca_contacts_partner_inner_main_scroller_raf",
            "ab_base_skills_dark_raf48",
            "ab_cand_skills_dark_raf48",
            "ab_base_skills_light_tp_rev",
            "ab_cand_skills_light_tp_rev",
            "ab_base_skills_dark_tp_rev",
            "ab_cand_skills_dark_tp_rev",
            "ab_base_inbox_light_raf48",
            "ab_cand_inbox_light_raf48",
        }
        relaunch_pid_holder: dict[str, int | None] = {"app": None}

        def _get_tracked_pids() -> dict[str, list[int]]:
            cur_wk = base._list_webkit_pids()
            return {
                "webcontent": cur_wk["webcontent"],
                "gpu": cur_wk["gpu"],
                "networking": cur_wk["networking"],
                "app": [relaunch_pid_holder["app"]] if relaunch_pid_holder["app"] else [],
            }

        ctrl = DiagControllerServer(
            evidence_dir=EVIDENCE_DIR,
            sample_tags=sample_tags,
            get_tracked_pids=_get_tracked_pids,
        )
        probe_port = ctrl.start()
        hydrated_python = base._resolve_hydrated_python(home)
        _patch_src_tree_for_diag(
            src_root=UI_SRC_DIR,
            probe_port=probe_port,
            ui_ref=UI_REF,
            fixtures_json_path=fixtures_json_path,
        )
        base._start_unmanaged_service(
            python_bin=hydrated_python,
            src_root=UI_SRC_DIR,
            desktop_env=desktop_env,
            api=api,
        )
        subprocess.run(["/usr/bin/pkill", "-x", "Safari"], capture_output=True, check=False)
        relaunch_proc = subprocess.Popen(
            [str(app_ref["binary"])],
            cwd=case_root,
            env=desktop_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        relaunch_pid_holder["app"] = relaunch_proc.pid
        owned_pids.add(relaunch_proc.pid)

        if not ctrl.ready_event.wait(timeout=60.0):
            raise TraceError("wkwebview_probe_never_connected")
        win_resize = _foreground_and_size_window()
        ctrl.win_rect = win_resize["rect"]
        report["webview_ready"] = ctrl.ready_payload
        report["window_resize"] = win_resize
        _log(f"WKWebView connected! ua={ctrl.ready_payload.get('ua', '')[:90]} resize={win_resize}")

        # Startup CGEvent calibration on /vaults: prove wheel_events>0 & scroll_events>0 across 3 CGEvent modes!
        ctrl.run_cmd("set_theme", theme="light")
        ctrl.run_cmd("navigate", url="/vaults", settle_ms=2000)
        cal: dict[str, Any] = {}
        chosen_mode = "continuous_phased"
        for m in ("continuous_phased", "continuous_plain", "pixel_plain"):
            c = ctrl.run_cmd("trackpad", selector="auto", pattern="calibrate", mode=m, tag=f"cal_{m}")
            cal[m] = {
                "wheel_events": c.get("wheel_events"),
                "scroll_events": c.get("scroll_events"),
                "actual_scroll_delta_y": c.get("actual_scroll_delta_y"),
                "wheel_delta_y_sum": c.get("wheel_delta_y_sum"),
                "target": (c.get("host_metrics") or {}).get("wheel", {}).get("target"),
            }
            _log(f"[calibrate {m}] {cal[m]}")
        for m in ("continuous_phased", "continuous_plain", "pixel_plain"):
            if (cal[m]["wheel_events"] or 0) > 0 and abs(cal[m]["actual_scroll_delta_y"] or 0) > 20:
                chosen_mode = m
                break
        report["wheel_calibration"] = {"chosen_mode": chosen_mode, "modes": cal}
        _log(f"Calibration selected wheel_mode={chosen_mode}")

        if TRACE_MODE == "causal_ablation":
            # Fast, targeted 6-arm causal proof on the exact 4 pages that stalled + /chat control!
            causal_targets = [
                ("skills", "/skills", "dark", "auto"),
                ("vaults", "/vaults", "dark", "auto"),
                ("contacts_partner", "/contacts/product", "light", "auto"),
                ("inbox", "/inbox", "light", "auto"),
                ("chat", f"/chat/{long_chat_sid}", "light", "chat_auto"),
            ]
            causal_arms = (
                "stock",
                "cursor_outside",
                "no_transition",
                "no_hover_pointer",
                "no_box_shadow",
                "inner_main_scroller",
                "glow_off",
            )
            causal_out: dict[str, Any] = {}
            for pkey, purl, ptheme, psel in causal_targets:
                ctrl.run_cmd("set_theme", theme=ptheme)
                nav = ctrl.run_cmd("navigate", url=purl, selector=psel, settle_ms=2200)
                page_arms: dict[str, Any] = {}
                arms_for_page = ("stock", "cursor_outside") if pkey == "chat" else causal_arms
                for arm in arms_for_page:
                    css_mode = "stock" if arm == "cursor_outside" else arm
                    ctrl.run_cmd("apply_ablation", mode=css_mode)
                    if arm == "cursor_outside":
                        ctrl.run_cmd("move_cursor", where="outside", selector=psel)
                        fast_tp = None
                    else:
                        ctrl.run_cmd("move_cursor", where="inside", selector=psel)
                        fast_tp = ctrl.run_cmd(
                            "trackpad",
                            selector=psel,
                            pattern="fast_swipe",
                            mode=chosen_mode,
                            tag=f"ca_{pkey}_{arm}_fast",
                        )
                    raf48 = ctrl.run_cmd(
                        "scroll_raf",
                        selector=psel,
                        duration_ms=2200,
                        step_px=48,
                        tag=f"ca_{pkey}_{arm}_raf",
                    )
                    raf160 = ctrl.run_cmd(
                        "scroll_raf",
                        selector=psel,
                        duration_ms=1500,
                        step_px=160,
                        tag=f"ca_{pkey}_{arm}_raf160",
                    )
                    page_arms[arm] = {"fast_trackpad": fast_tp, "raf_48": raf48, "raf_160": raf160}
                    r48_wc = ((raf48.get("host_metrics") or {}).get("cpu_rss") or {}).get("webcontent", {}).get("cpu_pct")
                    ftp_s = (
                        f"fastTP={fast_tp.get('fps')}fps(p95={fast_tp.get('dt_p95_ms')}ms,max={fast_tp.get('dt_max_ms')}ms,wh={fast_tp.get('wheel_events')})"
                        if fast_tp
                        else "fastTP=n/a"
                    )
                    _log(
                        f"[CAUSAL {pkey:16s} {ptheme:5s} {arm:20s}] {ftp_s} | "
                        f"rAF48={raf48.get('fps')}fps(p95={raf48.get('dt_p95_ms')}ms,max={raf48.get('dt_max_ms')}ms,>33={raf48.get('gt_33ms')},WC={r48_wc}%) | "
                        f"rAF160={raf160.get('fps')}fps(p95={raf160.get('dt_p95_ms')}ms)"
                    )
                ctrl.run_cmd("apply_ablation", mode="stock")
                causal_out[pkey] = {"url": purl, "theme": ptheme, "page": nav.get("page"), "arms": page_arms}
            report["causal_ablations"] = causal_out

            # Also record same-VM Baseline Contacts A/B reference (Light & Dark) when Candidate PR is provided!
            if CANDIDATE_UI_SRC_DIR is not None:
                _log(f"Phase 2b (Baseline {UI_REF[:10]}): Contacts A/B reference...")
                ab_base: dict[str, Any] = {}
                for bkey, burl in (
                    ("contacts_partner", "/contacts/product"),
                    ("contacts_mail_list", "/contacts?view=mail&open=thr_001"),
                ):
                    ab_base[bkey] = _measure_page(
                        ctrl, key=f"ab_base_{bkey}", url=burl, selector="auto", themes=("light", "dark"), wheel_mode=chosen_mode
                    )

                try:
                    ctrl.run_cmd("done", timeout=10.0)
                except Exception:
                    pass
                base._stop_app_and_runtime(case_root, relaunch_proc.pid, owned_pids)
                owned_pids.discard(relaunch_proc.pid)
                base._stop_unmanaged_service(
                    python_bin=hydrated_python,
                    src_root=UI_SRC_DIR,
                    desktop_env=desktop_env,
                    avibe_home=avibe_home,
                )

                _log(f"Phase 3 (Same-VM Candidate {CANDIDATE_UI_REF[:10]}): Starting Candidate PR UI...")
                _patch_src_tree_for_diag(
                    src_root=CANDIDATE_UI_SRC_DIR,
                    probe_port=probe_port,
                    ui_ref=CANDIDATE_UI_REF,
                    fixtures_json_path=fixtures_json_path,
                )
                base._start_unmanaged_service(
                    python_bin=hydrated_python,
                    src_root=CANDIDATE_UI_SRC_DIR,
                    desktop_env=desktop_env,
                    api=api,
                )
                with ctrl._owner_lock:
                    ctrl.owner_probe_id = None
                    ctrl.ready_payload = {}
                ctrl.ready_event.clear()
                subprocess.run(["/usr/bin/pkill", "-x", "Safari"], capture_output=True, check=False)
                relaunch_proc = subprocess.Popen(
                    [str(app_ref["binary"])],
                    cwd=case_root,
                    env=desktop_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                relaunch_pid_holder["app"] = relaunch_proc.pid
                owned_pids.add(relaunch_proc.pid)
                if not ctrl.ready_event.wait(timeout=60.0):
                    raise TraceError("candidate_wkwebview_probe_never_connected")
                cand_resize = _foreground_and_size_window()
                ctrl.win_rect = cand_resize["rect"]

                ab_cand: dict[str, Any] = {}
                cand_specs = [
                    ("contacts_partner_detail", "/contacts/product", "[data-split-detail-scroll]", ("light", "dark")),
                    ("contacts_partner_list", "/contacts/product", "[data-split-list-scroll]", ("light", "dark")),
                    ("contacts_mail_list", "/contacts?view=mail&open=thr_001", "[data-split-list-scroll]", ("light", "dark")),
                    ("contacts_mail_detail", "/contacts?view=mail&open=thr_001", "[data-split-detail-scroll]", ("light", "dark")),
                ]
                for ckey, curl, csel, cthemes in cand_specs:
                    ab_cand[ckey] = _measure_page(
                        ctrl, key=f"ab_cand_{ckey}", url=curl, selector=csel, themes=cthemes, wheel_mode=chosen_mode
                    )
                report["ab_contacts"] = {
                    "baseline_ref": UI_REF,
                    "candidate_ref": CANDIDATE_UI_REF,
                    "baseline": ab_base,
                    "candidate": ab_cand,
                }
        elif TRACE_MODE in ("appshell_ab", "eyes_only", "skills_ab"):
            # Same-VM old-vs-new signed macOS Avibe.app proof
            if TRACE_MODE == "eyes_only":
                ab_specs = []
            elif TRACE_MODE == "skills_ab":
                ab_specs = [("skills", "/skills", "auto", ("light", "dark"))]
            else:
                ab_specs = [
                    ("agents", "/agents", "auto", ("light", "dark")),
                    ("skills", "/skills", "auto", ("light", "dark")),
                    ("vaults", "/vaults", "auto", ("light", "dark")),
                    ("inbox", "/inbox", "auto", ("light", "dark")),
                ]
            _log(f"Phase 2 (Same-VM Baseline {UI_REF[:10]}, mode={TRACE_MODE}): Measuring...")
            ab_base: dict[str, Any] = {}
            for bkey, burl, bsel, bthemes in ab_specs:
                ab_base[bkey] = _measure_page(
                    ctrl, key=f"ab_base_{bkey}", url=burl, selector=bsel, themes=bthemes, wheel_mode=chosen_mode
                )
            eyes_seconds = int(os.environ.get("TRACE_EYES_SECONDS", "0") or "0")
            if eyes_seconds > 0:
                ab_base["working_eyes_5m"] = _measure_working_eyes_cost(
                    ctrl, get_tracked_pids=_get_tracked_pids, duration_s=eyes_seconds, label=f"base_{UI_REF[:10]}"
                )
                if ab_base["working_eyes_5m"]["dom"].get("error"):
                    raise TraceError(f"baseline_working_eyes_failed:{ab_base['working_eyes_5m']['dom']}")

            ab_cand: dict[str, Any] = {}
            if CANDIDATE_UI_SRC_DIR is not None:
                try:
                    ctrl.run_cmd("done", timeout=10.0)
                except Exception:
                    pass
                base._stop_app_and_runtime(case_root, relaunch_proc.pid, owned_pids)
                owned_pids.discard(relaunch_proc.pid)
                base._stop_unmanaged_service(
                    python_bin=hydrated_python,
                    src_root=UI_SRC_DIR,
                    desktop_env=desktop_env,
                    avibe_home=avibe_home,
                )

                _log(f"Phase 3 (Same-VM Candidate {CANDIDATE_UI_REF[:10]}, mode={TRACE_MODE}): Starting Candidate UI...")
                _patch_src_tree_for_diag(
                    src_root=CANDIDATE_UI_SRC_DIR,
                    probe_port=probe_port,
                    ui_ref=CANDIDATE_UI_REF,
                    fixtures_json_path=fixtures_json_path,
                )
                base._start_unmanaged_service(
                    python_bin=hydrated_python,
                    src_root=CANDIDATE_UI_SRC_DIR,
                    desktop_env=desktop_env,
                    api=api,
                )
                with ctrl._owner_lock:
                    ctrl.owner_probe_id = None
                    ctrl.ready_payload = {}
                ctrl.ready_event.clear()
                subprocess.run(["/usr/bin/pkill", "-x", "Safari"], capture_output=True, check=False)
                relaunch_proc = subprocess.Popen(
                    [str(app_ref["binary"])],
                    cwd=case_root,
                    env=desktop_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                relaunch_pid_holder["app"] = relaunch_proc.pid
                owned_pids.add(relaunch_proc.pid)
                if not ctrl.ready_event.wait(timeout=60.0):
                    raise TraceError("candidate_wkwebview_probe_never_connected")
                cand_resize = _foreground_and_size_window()
                ctrl.win_rect = cand_resize["rect"]

                for ckey, curl, csel, cthemes in ab_specs:
                    ab_cand[ckey] = _measure_page(
                        ctrl, key=f"ab_cand_{ckey}", url=curl, selector=csel, themes=cthemes, wheel_mode=chosen_mode
                    )
                if TRACE_MODE == "appshell_ab":
                    ctrl.run_cmd("navigate", url="/agents", selector="auto", settle_ms=1200)
                    arrow_probe = ctrl.run_cmd("sidebar_arrow_probe", href="/skills")
                    _log(f"[ab_cand_sidebar_arrow_probe] {json.dumps(arrow_probe)}")
                    ab_cand["sidebar_arrow_probe"] = arrow_probe
                if eyes_seconds > 0:
                    ab_cand["working_eyes_5m"] = _measure_working_eyes_cost(
                        ctrl,
                        get_tracked_pids=_get_tracked_pids,
                        duration_s=eyes_seconds,
                        label=f"cand_{CANDIDATE_UI_REF[:10]}",
                        require_turning=True,
                    )
                    if ab_cand["working_eyes_5m"]["dom"].get("error"):
                        raise TraceError(f"candidate_working_eyes_failed:{ab_cand['working_eyes_5m']['dom']}")
            report["ab_appshell"] = {
                "baseline_ref": UI_REF,
                "candidate_ref": CANDIDATE_UI_REF,
                "baseline": ab_base,
                "candidate": ab_cand,
            }
        else:
            pages_matrix: dict[str, Any] = {}
            page_specs = [
                ("agents", "/agents", "auto", ("light", "dark")),
                ("contacts_partner", "/contacts/product", "auto", ("light", "dark")),
                ("contacts_mail_list", "/contacts?view=mail&open=thr_001", "auto", ("light", "dark")),
                ("contacts_mail_thread", "/contacts?view=mail&open=thr_001", "[data-mail-thread-pane]", ("light", "dark")),
                ("skills", "/skills", "auto", ("light", "dark")),
                ("vaults", "/vaults", "auto", ("light", "dark")),
                ("inbox", "/inbox", "auto", ("light", "dark")),
                ("chat", f"/chat/{long_chat_sid}", "chat_auto", ("light", "dark")),
            ]
            for key, url, sel, themes in page_specs:
                pages_matrix[key] = _measure_page(ctrl, key=key, url=url, selector=sel, themes=themes, wheel_mode=chosen_mode)
            report["pages"] = pages_matrix

            # Built-in causal ablations on /vaults (5301px) and /contacts/product (2029px) in Light mode!
            ablations: dict[str, Any] = {}
            for ab_key, ab_url in (("vaults", "/vaults"), ("contacts_partner", "/contacts/product")):
                ctrl.run_cmd("set_theme", theme="light")
                ctrl.run_cmd("navigate", url=ab_url, settle_ms=2000)
                ab_res: dict[str, Any] = {}
                for arm in ("stock", "glow_off", "inner_main_scroller", "no_drag_region", "no_blur_sticky"):
                    ctrl.run_cmd("apply_ablation", mode=arm)
                    tp = ctrl.run_cmd("trackpad", selector="auto", pattern="steps_momentum", mode=chosen_mode, tag=f"ablation_{ab_key}_{arm}_tp")
                    over = ctrl.run_cmd("trackpad", selector="auto", pattern="overscroll_top", mode=chosen_mode, tag=f"ablation_{ab_key}_{arm}_over")
                    ab_res[arm] = {"trackpad_steps_momentum": tp, "trackpad_overscroll_top": over}
                    _log(
                        f"[ablation {ab_key} {arm}] target={tp.get('resolved_selector')} fps={tp.get('fps')} "
                        f"p95={tp.get('dt_p95_ms')}ms wh={tp.get('wheel_events')} sc={tp.get('scroll_events')} "
                        f"eff={tp.get('scroll_efficiency_ratio')} lat={tp.get('wheel_to_first_scroll_ms')}ms "
                        f"over={over.get('overscroll_top_px')}px"
                    )
                ctrl.run_cmd("apply_ablation", mode="stock")
                ablations[ab_key] = ab_res
            report["ablations"] = ablations

        try:
            ctrl.run_cmd("done", timeout=10.0)
        except Exception:
            pass

        sample_summaries: dict[str, Any] = {}
        for sf in sorted(EVIDENCE_DIR.glob("sample-*.txt")):
            sample_summaries[sf.stem] = base._summarize_sample_file(sf)
        report["sample_summaries"] = sample_summaries
        report["ok"] = True
        return 0
    except Exception as exc:
        report["error"] = repr(exc)
        _log(f"FATAL: {exc!r}")
        return 1
    finally:
        if relaunch_proc is not None:
            try:
                base._stop_app_and_runtime(case_root, relaunch_proc.pid, owned_pids)
            except Exception:
                pass
        if hydrated_python is not None:
            for sroot in (CANDIDATE_UI_SRC_DIR, UI_SRC_DIR):
                if sroot is None:
                    continue
                try:
                    base._stop_unmanaged_service(
                        python_bin=hydrated_python,
                        src_root=sroot,
                        desktop_env=desktop_env,
                        avibe_home=avibe_home,
                    )
                except Exception:
                    pass
        if ctrl is not None:
            try:
                ctrl.close()
            except Exception:
                pass
        (EVIDENCE_DIR / "contacts-wkwebview-trace.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        _log(f"Wrote evidence to {EVIDENCE_DIR / 'contacts-wkwebview-trace.json'} (ok={report['ok']})")


if __name__ == "__main__":
    raise SystemExit(main())
