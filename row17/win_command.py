"""Row 17b: `vibe upgrade` of a published 3.2.14 on Windows, as the repository's own smoke does it, but the engine may be fetched.

win_command.py MASTER_CHECKOUT WHEEL WORK
"""
import hashlib
import shutil
import sys
import time
from pathlib import Path

root, wheel, work = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), Path(sys.argv[3]).resolve()
sys.path.insert(0, str(root))
from scripts import smoke_script_home_upgrade as smoke  # noqa: E402

plain_env, plain_download = smoke.build_isolated_env, smoke.download_verified
version = wheel.name.split("-")[1]
smoke.parse_candidate_wheel_spec = lambda _spec: ("file:", hashlib.sha256(wheel.read_bytes()).hexdigest(), wheel.name, version)


def env(**kwargs):
    made = plain_env(**kwargs)
    made.pop("VIBE_MODEL_HUB_ENGINE_OFFLINE")
    return made


def download(url, dest, expected, **kwargs):
    if url != "file:":
        return plain_download(url, dest, expected, **kwargs)
    dest.parent.mkdir(parents=True, exist_ok=True)
    return Path(shutil.copy(wheel, dest))


smoke.build_isolated_env, smoke.download_verified = env, download
work.mkdir(parents=True, exist_ok=True)
begin = time.monotonic()
try:
    evidence = smoke.run_smoke(work, work / "evidence.json", candidate_wheel_spec="")
    good = evidence.get("ok") is True
    print(evidence, flush=True)
except Exception as error:  # noqa: BLE001
    good = False
    print("SMOKE_FAILED", str(error)[:1500], flush=True)
home = work / "home-primary"
said = ""
logs = [p for p in sorted(home.rglob("*")) if p.is_file() and p.suffix in (".log", ".json") and any(w in p.name for w in ("restart", "activat", "upgrade", "handoff"))]
print("the files of the update:", [str(p.relative_to(home)) for p in logs], flush=True)
for path in logs:
    text = path.read_text(encoding="utf-8", errors="replace")
    said += text
    print(f"--- {path.name}", *text.splitlines()[-30:], sep="\n", flush=True)
for path in sorted((home / "logs").glob("vibe*.log")):
    print(f"--- {path.name}", *[x[:240] for x in path.read_text(encoding="utf-8", errors="replace").splitlines() if "ngine" in x][:14], sep="\n", flush=True)
left = [f"{p.name[:70]} {p.stat().st_size}" for p in home.glob("runtime/model-hub/engine/downloads/*") if p.is_file()]
print("the engine's folder:", left, "whole upgrade and restarts:", round(time.monotonic() - begin), "s", flush=True)
fetched = "engine archive: ready" in said and "Model Hub engine of this version: done" in said and not any(x.split()[0].endswith(".tmp") for x in left)
print("RESULT row 17b,", version, "GREEN" if good and fetched else f"RED smoke={good} fetched={fetched}", flush=True)
sys.exit(0 if good and fetched else 1)
