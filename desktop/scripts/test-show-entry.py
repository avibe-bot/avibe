#!/usr/bin/env python3
"""Exercise the real macOS installer without launching apps or touching user roots.

Usage: python3 desktop/scripts/test-show-entry.py /path/to/compiled/show-entry
"""
import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def fingerprint(path):
    return {
        str(item.relative_to(path)): hashlib.sha256(item.read_bytes()).hexdigest()
        for item in sorted(path.rglob("*"))
        if item.is_file()
    }


def exercise(launcher, root):
    host = root / "Acceptance Avibe.app"
    (host / "Contents").mkdir(parents=True)
    (host / "Contents/Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": "bot.avibe.show-entry.acceptance",
    }))
    show = root / "server-show-content"
    show.write_text("This Show belongs to the instance, not the launcher.")
    show_before = show.read_bytes()

    def install(key, destination, **changes):
        request = {
            "key": key, "title": "Same Show", "hostApplication": str(host),
            "destination": str(destination), "icon": None,
            "failureTitle": "Could not open Show", "failureBody": "Open it in Avibe.",
            "acknowledge": "OK", **changes,
        }
        result = subprocess.run(
            [str(launcher), "--install"], input=json.dumps(request), text=True,
            capture_output=True, check=False, env={
                **os.environ, "HOME": str(root / "home"), "CFFIXED_USER_HOME": str(root / "home"),
                "XDG_CONFIG_HOME": str(root / "home/config"), "XDG_CACHE_HOME": str(root / "home/cache"),
                "XDG_DATA_HOME": str(root / "home/data"),
            },
        )
        return result

    a = root / "Apps A" / "Same Show.app"
    b = root / "Apps B" / "Same Show.app"
    assert install("a" * 64, a).returncode == 0
    assert install("b" * 64, b).returncode == 0
    first = fingerprint(a)
    assert install("a" * 64, a).returncode == 0
    assert fingerprint(a) == first, "repeat install changed the sealed application"
    assert install("b" * 64, a).returncode != 0
    assert fingerprint(a) == first, "a different target overwrote the original"
    identities = []
    for app in (a, b):
        info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
        identities.append(info["CFBundleIdentifier"])
        assert info["CFBundleDisplayName"] == "Same Show"
        assert info["AvibeHostApplication"] == str(host)
        assert (app / "Contents/Resources/Show.icns").read_bytes().startswith(b"icns")
        subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], check=True)
    assert identities[0] != identities[1]
    # A tampered signed receipt cannot pass a repeated install as if unchanged.
    plist = a / "Contents/Info.plist"
    info = plistlib.loads(plist.read_bytes())
    info["CFBundleDisplayName"] = "Changed after signing"
    plist.write_bytes(plistlib.dumps(info))
    assert install("a" * 64, a).returncode != 0
    shutil.rmtree(a)
    assert show.read_bytes() == show_before
    assert install("a" * 64, a).returncode == 0
    assert show.read_bytes() == show_before
    assert not list(root.rglob(".show-*.app")), "staging bundles leaked"
    return {
        "identities": identities,
        "sameNameDifferentTargets": True,
        "repeatInstallPreservesSeal": True,
        "conflictingTargetRefused": True,
        "tamperedSealRefused": True,
        "removeEntryPreservesShow": True,
        "reinstallAfterRemoval": True,
        "launchServices": "not exercised",
        "developerIDAndNotarization": "not exercised; generated entries use local ad-hoc signatures",
    }


if __name__ == "__main__":
    launcher = Path(sys.argv[1]).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="avibe-show-entry-test-") as temporary:
        print(json.dumps(exercise(launcher, Path(temporary)), indent=2))
