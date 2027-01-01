"""What one regular look at the engine list costs an idle Avibe: CPU seconds of the service and what it starts. look_cost.py WORK SOURCE"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORK, SOURCE = sys.argv[1], sys.argv[2]
sys.argv = [sys.argv[0], WORK, SOURCE, str(HERE / "engines/v8.1.37-5.json")]
sys.path[:0] = [str(HERE), str(HERE.parent / "halfb")]
import engine_channel_e2e as e  # noqa: E402
import vibe.model_hub_runtime.adapter as adapter  # noqa: E402

SOURCE_FILE = Path(adapter.__file__)
OLD = "delay = random.uniform(720, 1080)"
TICK, MINUTES = os.sysconf("SC_CLK_TCK"), 8


def spent(home):
    """utime, stime and those of ended children, of every process of this home but the engine itself; and bytes read."""
    cpu = read = 0
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if str(home) not in (proc / "environ").read_text(errors="replace") or "cli-proxy-api" in os.readlink(proc / "exe"):
                continue
            cpu += sum(map(int, (proc / "stat").read_text().rsplit(")", 1)[1].split()[11:15])) / TICK
            read += int((proc / "io").read_text().split("rchar: ")[1].split()[0])
        except (OSError, IndexError):
            continue
    return cpu, read


a = e.Avibe("one", automatic=True)
a.run("vibe", "runtime", "prepare", check=False, timeout=900)
found = []
for seconds in (None, 15):
    if seconds:
        text = SOURCE_FILE.read_text()
        assert text.count(OLD) == 1
        SOURCE_FILE.write_text(text.replace(OLD, f"delay = {seconds}; logger.info('ONE LOOK')"))
    a.start()
    a.run_engine()
    e.until(lambda: a.engine() and a.row().get("active_release"), "the engine serves", 300)
    time.sleep(120)
    looks, (cpu, read) = a.log().count("ONE LOOK"), spent(a.data)
    time.sleep(MINUTES * 60)
    later = spent(a.data)
    found.append((a.log().count("ONE LOOK") - looks, later[0] - cpu, later[1] - read))
    print(f"    {MINUTES} idle minutes, {found[-1][0]} looks: {found[-1][1]:.1f} CPU seconds, {found[-1][2] / 1e6:.0f} MB read", flush=True)
    a.stop()
looks = found[1][0]
print("RESULT one look costs", json.dumps({"cpu_seconds": round((found[1][1] - found[0][1]) / max(looks, 1), 2), "mb_read": round((found[1][2] - found[0][2]) / max(looks, 1) / 1e6, 1), "looks": looks}), flush=True)
sys.exit(0 if looks > 10 else 1)
