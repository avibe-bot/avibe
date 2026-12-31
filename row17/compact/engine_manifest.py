"""engine_manifest.py TREE FOLDER: the engine TREE pins, for this machine, checked against its own manifest; prints the path of the offline manifest."""
import hashlib
import json
import platform
import subprocess
import sys
from pathlib import Path

tree, folder = Path(sys.argv[1]), Path(sys.argv[2]).resolve()
manifest = json.loads((tree / "vibe/model_hub_runtime/cliproxyapi_manifest.json").read_text())
here = {"Darwin": "darwin", "Linux": "linux"}[platform.system()] + "-" + {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x64" if platform.system() == "Darwin" else "amd64"}[platform.machine()]
[asset] = [each for each in manifest["assets"] if each["platform"] == here]
folder.mkdir(parents=True, exist_ok=True)
archive = folder / asset["url"].rsplit("/", 1)[1]
if not archive.exists():
    subprocess.run(["gh", "release", "download", manifest["asset_release_tag"], "-R", "avibe-bot/avibe", "-p", archive.name, "-D", str(folder)], check=True)
if hashlib.sha256(archive.read_bytes()).hexdigest() != asset["sha256"] or archive.stat().st_size != asset["size_bytes"]:
    raise SystemExit("the engine is not the one this tree pins")
asset["url"] = archive.as_uri()
(folder / "offline-manifest.json").write_text(json.dumps(manifest))
print(folder / "offline-manifest.json")
