"""Compare the local Iroh probe with the ordinary Android builds."""

from pathlib import Path
from zipfile import ZipFile


APK = Path(__file__).resolve().parents[1] / "app/build/outputs/apk"
ABIS = {"arm64-v8a", "armeabi-v7a", "x86", "x86_64"}


def inspect(path: Path, *, probe: bool) -> dict[str, bytes]:
    with ZipFile(path) as apk:
        libraries = {
            entry.filename: entry for entry in apk.infolist() if entry.filename.endswith((".so", ".dll", ".dylib"))
        }
        expected = (
            {f"lib/{abi}/{name}.so" for abi in ABIS for name in ("libiroh_ffi", "libjnidispatch")} if probe else set()
        )
        if libraries.keys() != expected:
            raise SystemExit(
                f"{path.name}: missing {sorted(expected - libraries.keys())}, "
                f"unexpected {sorted(libraries.keys() - expected)}"
            )
        for name, entry in sorted(libraries.items()):
            print(f"{name}: {entry.file_size:,} bytes ({entry.compress_size:,} in APK)")
        print(f"{path.name}: {path.stat().st_size:,} bytes")
        return {name: apk.read(name) for name in apk.namelist() if name.startswith("assets/mobile/")}


if __name__ == "__main__":
    baseline = APK / "debug/app-debug.apk"
    qualified = APK / "irohProbe/app-irohProbe.apk"
    assets = inspect(baseline, probe=False)
    inspect(APK / "release/app-release-unsigned.apk", probe=False)
    if not assets or assets != inspect(qualified, probe=True):
        raise SystemExit("Expected identical mobile assets in the debug and probe APKs")
    print(f"Probe minus debug: {qualified.stat().st_size - baseline.stat().st_size:+,} bytes")
