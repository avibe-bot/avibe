#!/usr/bin/env python3
"""Verify the real files before the walk with the release's own checks (pinned production signer)."""
import os
from pathlib import Path
import sys

sys.path.insert(0, "scripts")
from android_apk_verify import verify_signed_apk  # noqa: E402

apks = Path(sys.argv[1])
files = [("old-signed.apk", os.environ["OLD_VERSION"], os.environ["OLD_CODE"], os.environ["PUBLIC_OLD_SHA256"])]
if os.environ.get("RELEASE_RUN_ID"):
    files.append(("new-signed.apk", os.environ["NEW_VERSION"], os.environ["NEW_CODE"], os.environ["SIGNED_NEW_SHA256"]))
for name, version, code, digest in files:
    meta, sha, cert = verify_signed_apk(
        apks / name, expected_version_name=version, expected_version_code=code, expected_apk_sha256=digest
    )
    print(f"[apk] {name}: {meta.package_id} {meta.version_name} ({meta.version_code}) sha256={sha} signer={cert}")
