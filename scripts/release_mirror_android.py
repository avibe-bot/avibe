"""Authorize first publication of Android release APKs at the release mirror boundary.

A release writer without the Android keystore could publish an ``android-v*``
tag with an unrelated APK, and scheduled or manual mirror runs bypass
``workflow_run`` filters. Before mirroring or promoting new Android release
assets onto ``dl.avibe.bot``, this module verifies:

- the ``.apk.sha256`` sidecar matches ``<apk_sha256>  <apk_name>\\n`` (size,
  GitHub digest, and downloaded bytes);
- the downloaded APK verifies with APK Signature Scheme v2 under the pinned
  public production release certificate (``ANDROID_RELEASE_CERT_SHA256``),
  without holding any signing secrets;
- the APK's package ID is ``bot.avibe.android``, non-debuggable, 16 KB aligned,
  and its ``(versionName, versionCode)`` match the ``android-v<name>-<code>``
  tag.
"""

from __future__ import annotations

from pathlib import Path
import re
from runpy import run_path
import sys
import tempfile
from typing import Callable, Mapping


_verify = run_path(str(Path(__file__).with_name("android_apk_verify.py")))
ANDROID_RELEASE_CERT_SHA256 = _verify["ANDROID_RELEASE_CERT_SHA256"]
MAX_APK_BYTES = _verify["MAX_APK_BYTES"]
MAX_SIDECAR_BYTES = _verify["MAX_SIDECAR_BYTES"]

_ANDROID_TAG_RE = re.compile(r"android-v((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))-([1-9][0-9]*)")


def admitted_android_names(
    tag: str,
    assets: Mapping[str, tuple[int, str]],
    pinned: set[str],
    fetch_to_path: Callable[[str, Path, int], None],
    *,
    build_tools: Path | None = None,
    expected_cert_sha256: str = ANDROID_RELEASE_CERT_SHA256,
) -> tuple[set[str], bool]:
    """Return ``(admitted asset names, unverified_android)`` for an ``android-v*`` tag.

    Already-pinned names survive without re-downloading the APK (immutable
    mirror digest checks still apply in ``release_mirror``). Any unpinned
    Android APK/sidecar pair must pass cryptographic and metadata verification
    before admission; extra unpinned names on ``android-v*`` tags are withheld.
    """
    match = _ANDROID_TAG_RE.fullmatch(tag)
    if match is None:
        return set(assets.keys()) & pinned, True
    version_name, version_code = match.groups()
    apk_name = f"Avibe_{version_name}-{version_code}_android.apk"
    sha_name = f"{apk_name}.sha256"
    required = {apk_name, sha_name}

    admitted = {name for name in assets if name in pinned}
    for name in sorted(assets.keys() - required - pinned):
        print(
            f"warning: withholding Android asset: {tag}/{name}: unsupported name for Android release",
            file=sys.stderr,
        )

    if required <= admitted:
        # Both required assets are already pinned; validate sidecar semantics in memory.
        try:
            _, apk_sha = assets[apk_name]
            sha_size, sha_digest = assets[sha_name]
            _verify["verify_sidecar_metadata"](apk_name, apk_sha, sha_size, sha_digest)
        except ValueError as exc:
            print(f"warning: Android release sidecar invalid: {tag}: {exc}", file=sys.stderr)
            return admitted, True
        return admitted, False

    if not required <= assets.keys():
        print(
            f"warning: withholding Android release: {tag}: incomplete APK and SHA-256 pair",
            file=sys.stderr,
        )
        return admitted, True

    apk_size, apk_sha = assets[apk_name]
    sha_size, sha_digest = assets[sha_name]
    try:
        expected_sidecar = _verify["verify_sidecar_metadata"](apk_name, apk_sha, sha_size, sha_digest)
        if not 0 < apk_size <= MAX_APK_BYTES:
            raise ValueError("invalid Android APK size")
        with tempfile.TemporaryDirectory(prefix="avibe-android-proof-") as temporary:
            temp_dir = Path(temporary)
            sha_path = temp_dir / sha_name
            apk_path = temp_dir / apk_name
            fetch_to_path(sha_name, sha_path, MAX_SIDECAR_BYTES)
            if sha_path.read_bytes() != expected_sidecar:
                raise ValueError(f"downloaded sidecar bytes do not match canonical checksum for {apk_name}")
            fetch_to_path(apk_name, apk_path, MAX_APK_BYTES)
            _verify["verify_signed_apk"](
                apk_path,
                build_tools=build_tools,
                expected_version_name=version_name,
                expected_version_code=version_code,
                expected_cert_sha256=expected_cert_sha256,
                expected_apk_sha256=apk_sha,
            )
    except (ValueError, OSError) as exc:
        print(f"warning: withholding Android release: {tag}: {exc}", file=sys.stderr)
        return admitted, True

    return admitted | required, False
