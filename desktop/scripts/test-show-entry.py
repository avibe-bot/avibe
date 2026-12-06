#!/usr/bin/env python3
"""Exercise the real macOS installer without launching apps or touching user roots.

Usage: python3 desktop/scripts/test-show-entry.py /path/to/compiled/show-entry [/path/to/previous/show-entry]

With a previous build's launcher, also checks that installing over an entry made
by it replaces only the launcher program (#4972) and that a refresh never creates
an entry.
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


def exercise(launcher, root, previous=None):
    host = root / "Acceptance Avibe.app"
    (host / "Contents").mkdir(parents=True)
    (host / "Contents/Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": "bot.avibe.show-entry.acceptance",
    }))
    show = root / "server-show-content"
    show.write_text("This Show belongs to the instance, not the launcher.")
    show_before = show.read_bytes()

    def install(key, destination, program=launcher, **changes):
        request = {
            "key": key, "title": "Same Show", "hostApplication": str(host),
            "destination": str(destination), "icon": None,
            "failureTitle": "Could not open Show", "failureBody": "Open it in Avibe.",
            "acknowledge": "OK", **changes,
        }
        result = subprocess.run(
            [str(program), "--install"], input=json.dumps(request), text=True,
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
    refreshed = None
    if previous:
        old = root / "Apps C" / "Older Show.app"
        assert install("c" * 64, old, program=previous).returncode == 0
        before = fingerprint(old)
        info_before = plistlib.loads((old / "Contents/Info.plist").read_bytes())
        assert "AvibeLauncherDigest" not in info_before
        assert install("c" * 64, old, refreshOnly=True).returncode == 0
        after = fingerprint(old)
        assert after["Contents/MacOS/show-entry"] != before["Contents/MacOS/show-entry"]
        assert after["Contents/Resources/Show.icns"] == before["Contents/Resources/Show.icns"]
        info_after = plistlib.loads((old / "Contents/Info.plist").read_bytes())
        digest = info_after.pop("AvibeLauncherDigest")
        assert digest == hashlib.sha256(launcher.read_bytes()).hexdigest()
        assert info_after == info_before, "a refresh changed more than the launcher record"
        subprocess.run(["codesign", "--verify", "--deep", "--strict", str(old)], check=True)
        assert install("c" * 64, old, refreshOnly=True).returncode == 0
        assert fingerprint(old) == after, "a current launcher was rewritten"
        missing = root / "Apps D" / "Removed Show.app"
        assert install("d" * 64, missing, refreshOnly=True).returncode != 0
        assert not missing.exists(), "a refresh created an entry"
        refreshed = True
    assert not list(root.rglob(".show-*.app")), "staging bundles leaked"
    return {
        "previousLauncherRefreshed": refreshed if previous else "not exercised",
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
    previous = Path(sys.argv[2]).resolve(strict=True) if len(sys.argv) > 2 else None
    with tempfile.TemporaryDirectory(prefix="avibe-show-entry-test-") as temporary:
        print(json.dumps(exercise(launcher, Path(temporary), previous), indent=2))
