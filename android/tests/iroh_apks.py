"""Verify the native library matrix for direct downloads, test APKs and the release bundle."""

import argparse
from pathlib import Path
from zipfile import ZipFile


OUTPUTS = Path(__file__).resolve().parents[1] / "app/build/outputs"
APK = OUTPUTS / "apk"
ARM = {"arm64-v8a", "armeabi-v7a"}
ABIS = ARM | {"x86", "x86_64"}


def inspect(path: Path, abis: set[str], prefix: str = "") -> dict[str, bytes]:
    with ZipFile(path) as apk:
        libraries = {}
        for entry in apk.infolist():
            name = entry.filename
            if entry.is_dir() or not (name.startswith(f"{prefix}lib/") or name.endswith((".so", ".dll", ".dylib"))):
                continue
            if name in libraries:
                raise SystemExit(f"{path.name}: duplicate library {name}")
            libraries[name] = entry
        expected = {f"{prefix}lib/{abi}/{name}.so" for abi in abis for name in ("libiroh_ffi", "libjnidispatch")}
        if libraries.keys() != expected:
            raise SystemExit(
                f"{path.name}: missing {sorted(expected - libraries.keys())}, "
                f"unexpected {sorted(libraries.keys() - expected)}"
            )
        for name, entry in sorted(libraries.items()):
            print(f"{name}: {entry.file_size:,} bytes ({entry.compress_size:,} in archive)")
        print(f"{path.name}: {path.stat().st_size:,} bytes")
        return {name: apk.read(name) for name in apk.namelist() if name.startswith("assets/mobile/")}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-apk", type=Path, help="Check only the direct-download APK before upload.")
    args = parser.parse_args()
    if args.release_apk is not None:
        inspect(args.release_apk, ARM)
        raise SystemExit(0)

    baseline = APK / "debug/app-debug.apk"
    qualified = APK / "irohProbe/app-irohProbe.apk"
    assets = inspect(baseline, ABIS)
    inspect(APK / "release/app-release-unsigned.apk", ARM)
    inspect(APK / "fixture/app-fixture.apk", ABIS)
    inspect(OUTPUTS / "bundle/release/app-release.aab", ABIS, "base/")
    if not assets or assets != inspect(qualified, ABIS):
        raise SystemExit("Expected identical mobile assets in the debug and probe APKs")
    print(f"Probe minus debug: {qualified.stat().st_size - baseline.stat().st_size:+,} bytes")
