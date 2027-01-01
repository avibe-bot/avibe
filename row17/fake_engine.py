"""The real engine behind a wrapper: STATE/mode says whether it runs, only fails, or kills the service each time it is started."""
import hashlib
import io
import json
import tarfile
import urllib.request
from pathlib import Path


def wrap(venv, state, quick):
    """Names the wrapper as the engine of the installed package. Gives (its name in the downloads folder, its bytes)."""
    state.mkdir(parents=True, exist_ok=True)
    package = next(Path(venv).glob("lib/python*/site-packages/vibe/model_hub_runtime"))
    manifest = json.loads((package / "cliproxyapi_manifest.json").read_text())
    asset = next(each for each in manifest["assets"] if each["platform"] == "linux-amd64")
    raw = urllib.request.urlopen(asset["url"], timeout=120).read()
    assert hashlib.sha256(raw).hexdigest() == asset["sha256"]
    with tarfile.open(fileobj=io.BytesIO(raw)) as held:
        (state / "real").write_bytes(held.extractfile(next(m for m in held if m.name.endswith(asset["bin_path"]))).read())
    (state / "real").chmod(0o755)
    wrapper = f"""#!/bin/sh
    M=$(cat {state}/mode)
    echo "$(date +%s) $M" >> {state}/starts
    case "$M" in
      fails) exit 1 ;;
      kills) for P in $(pgrep -f service_main.py); do kill -9 "$P"; done; sleep 2; exit 1 ;;
    esac
    exec {state}/real "$@"
    """.encode()
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as held:
        info = tarfile.TarInfo(asset["bin_path"])
        info.size, info.mode = len(wrapper), 0o755
        held.addfile(info, io.BytesIO(wrapper))
    packed = packed.getvalue()
    name = asset["url"].rsplit("/", 1)[1]
    asset.update(sha256=hashlib.sha256(packed).hexdigest(), size_bytes=len(packed), binary_sha256=hashlib.sha256(wrapper).hexdigest())
    (package / "cliproxyapi_manifest.json").write_text(json.dumps(manifest))
    if quick:
        hub = package.parent.parent / "core/handlers/model_hub/retry.py"
        for path, changes in ((package / "lifecycle.py", {"(300, 600, 1200, 2400, 3600)": "(5, 10, 20, 40, 60)", "(300, 1200, 3600, 86400)": "(5, 20, 60, 240)"}),
                              (hub, {"ENGINE_TRIES_APART_SECONDS = 60.0": "ENGINE_TRIES_APART_SECONDS = 2.0", "ENGINE_MISSING_RETRY_SECONDS = 30.0": "ENGINE_MISSING_RETRY_SECONDS = 1.0"})):
            text = path.read_text()
            for old, new in changes.items():
                assert text.count(old) == 1, old
                text = text.replace(old, new)
            path.write_text(text)
    return f"{asset['sha256']}-{name}", packed
