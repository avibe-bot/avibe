#!/usr/bin/env python3
"""Print a closed summary of the Health seed helper's crash report to the public log.

Used by an always-run step of ``ios-real-instance-gate.yml`` and ``ios-health-recording.yml``. It
reads only the newest ``AvibeHealthSeedHelper*.ips`` in ``~/Library/Logs/DiagnosticReports`` that was
written inside the job window (``EVIDENCE_WINDOW_SECONDS``) and prints a closed set of fields, each
line cut to the charset ``[A-Za-z0-9_.:+<>$ -]`` and 160 characters: no paths (a field containing a
slash is replaced by ``-``), no long hex numbers (an address prints as ``0x-``), no raw report text.
Nothing is uploaded. ``CRASH_REPORT_DIR`` is for tests only.
"""
import json
import os
import re
import time
from pathlib import Path

PROCESS = "AvibeHealthSeedHelper"
UNSAFE = re.compile(r"[^A-Za-z0-9_.:+<>$ -]")

ADDRESS = re.compile(r"0[xX][0-9a-fA-F]{5,}")

def clean(value):
    text = str(value)
    # Anything that looks like a path is dropped whole (printed as "-"), not just stripped of its slashes.
    if "/" in text or "\\" in text:
        return "-"
    # A long hex number is an address (ASLR) and never printed.
    text = ADDRESS.sub("0x-", text)
    return UNSAFE.sub("", text.replace(",", " "))[:160]

def out(line):
    print("[crash-report] " + UNSAFE.sub("", ADDRESS.sub("0x-", line))[:160])

root = Path(os.environ.get("CRASH_REPORT_DIR") or Path.home() / "Library/Logs/DiagnosticReports")
try:
    window = int(os.environ.get("EVIDENCE_WINDOW_SECONDS", ""))
except ValueError:
    window = 3600
now = time.time()
reports = []
try:
    if root.is_dir():
        for path in root.glob(PROCESS + "*.ips"):
            try:
                modified = path.stat().st_mtime
            except OSError:
                continue
            if now - modified <= window:
                reports.append((modified, str(path)))
except OSError:
    out("unreadable")
    raise SystemExit(0)
if not reports:
    out("none")
    raise SystemExit(0)
newest = Path(max(reports)[1])

try:
    text = newest.read_text(encoding="utf-8", errors="replace")
    try:
        body = json.loads(text.split("\n", 1)[1])
    except (IndexError, ValueError):
        body = json.loads(text)
    if body.get("procName") != PROCESS:
        out("other process")
        raise SystemExit(0)
    exception = body.get("exception") or {}
    termination = body.get("termination") or {}
    out("process " + PROCESS)
    out("exception type: %s signal: %s" % (clean(exception.get("type", "-")), clean(exception.get("signal", "-"))))
    out("exception codes: %s" % clean(exception.get("codes", "-")))
    out("termination namespace: %s indicator: %s" % (clean(termination.get("namespace", "-")), clean(termination.get("indicator", "-"))))
    threads = body.get("threads") or []
    images = body.get("usedImages") or []
    index = body.get("faultingThread")
    if not isinstance(index, int) or not 0 <= index < len(threads):
        index = next((i for i, t in enumerate(threads) if t.get("triggered")), None)
    frames = (threads[index].get("frames") or []) if index is not None else []
    for number, frame in enumerate(frames[:12]):
        image_index = frame.get("imageIndex")
        image = images[image_index].get("name", "-") if isinstance(image_index, int) and 0 <= image_index < len(images) else "-"
        out("frame %d %s+%s" % (number, clean(image), clean(frame.get("symbol", "-"))))
except SystemExit:
    raise
except Exception:
    out("unreadable")
