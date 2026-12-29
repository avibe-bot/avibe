"""Exercise the pre-upload command with synthetic native library inventories."""

from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile


RELEASE = [
    "lib/arm64-v8a/libiroh_ffi.so",
    "lib/arm64-v8a/libjnidispatch.so",
    "lib/armeabi-v7a/libiroh_ffi.so",
    "lib/armeabi-v7a/libjnidispatch.so",
]


class ReleaseApkTest(unittest.TestCase):
    def check(self, entries: list[str]) -> subprocess.CompletedProcess[str]:
        with TemporaryDirectory() as tmp:
            apk = Path(tmp) / "app-release-unsigned.apk"
            with ZipFile(apk, "w") as archive:
                archive.writestr("classes.dex", b"fixture")
                for entry in entries:
                    archive.writestr(entry, b"fixture")
            return subprocess.run(
                [sys.executable, "-ES", str(Path(__file__).with_name("iroh_apks.py")), "--release-apk", str(apk)],
                capture_output=True,
                text=True,
            )

    def test_accepts_exact_arm_payload_without_other_builds(self) -> None:
        result = self.check(RELEASE)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_missing_or_unexpected_libraries(self) -> None:
        for entries, reason in [
            ([], "missing"),
            (RELEASE[1:], RELEASE[0]),
            (RELEASE + ["lib/x86/libiroh_ffi.so"], "lib/x86/libiroh_ffi.so"),
            (RELEASE + ["lib/x86_64/libjnidispatch.so"], "lib/x86_64/libjnidispatch.so"),
            (RELEASE + ["lib/arm64-v8a/libextra.so"], "libextra.so"),
            (RELEASE + ["assets/linux-x86/libiroh_ffi.so"], "assets/linux-x86"),
        ]:
            with self.subTest(reason=reason):
                result = self.check(entries)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(reason, result.stderr)

    def test_rejects_duplicate_library(self) -> None:
        with self.assertWarnsRegex(UserWarning, "Duplicate name"):
            result = self.check(RELEASE + [RELEASE[0]])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("duplicate library", result.stderr)


if __name__ == "__main__":
    unittest.main()
