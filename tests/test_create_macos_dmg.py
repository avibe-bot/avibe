"""Verify bounded transient-contention retries in desktop/scripts/create-macos-dmg.sh."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "desktop" / "scripts" / "create-macos-dmg.sh"


def _setup_fixture(
    tmp_path: Path,
    verify_outcomes: list[tuple[int, str]],
    *,
    output_name: str = "Avibe.dmg",
) -> tuple[Path, Path, Path, Path, Path]:
    app = tmp_path / "Avibe.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Helpers").mkdir(parents=True)
    (app / "Contents" / "Helpers" / "cua-driver").write_bytes(b"helper")
    output = tmp_path / "out" / output_name

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    verify_log = tmp_path / "verify-calls.log"
    sleep_log = tmp_path / "sleep-calls.log"
    state_file = tmp_path / "verify-outcomes.json"
    state_file.write_text(json.dumps(verify_outcomes), encoding="utf-8")

    codesign = bin_dir / "codesign"
    codesign.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if '-dv' in sys.argv:\n"
        "    print('Authority=Developer ID Application: Test (TEAM123)')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    codesign.chmod(0o755)

    hdiutil = bin_dir / "hdiutil"
    hdiutil.write_text(
        f"#!{sys.executable}\n"
        "import json\n"
        "from pathlib import Path\n"
        "import sys\n"
        "subcmd = sys.argv[1]\n"
        "if subcmd == 'create':\n"
        "    Path(sys.argv[-1]).write_bytes(b'dmg-bytes')\n"
        "    sys.exit(0)\n"
        "if subcmd == 'verify':\n"
        f"    log_path = Path({str(verify_log)!r})\n"
        f"    state_path = Path({str(state_file)!r})\n"
        "    with log_path.open('a', encoding='utf-8') as f:\n"
        "        f.write(sys.argv[2] + '\\n')\n"
        "    outcomes = json.loads(state_path.read_text(encoding='utf-8'))\n"
        "    rc, msg = outcomes.pop(0)\n"
        "    state_path.write_text(json.dumps(outcomes), encoding='utf-8')\n"
        "    if msg:\n"
        "        stream = sys.stdout if rc == 0 else sys.stderr\n"
        "        print(msg, file=stream)\n"
        "    sys.exit(rc)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    hdiutil.chmod(0o755)

    sleep_bin = bin_dir / "sleep"
    sleep_bin.write_text(
        f"#!{sys.executable}\n"
        "from pathlib import Path\n"
        "import sys\n"
        f"with Path({str(sleep_log)!r}).open('a', encoding='utf-8') as f:\n"
        "    f.write(' '.join(sys.argv[1:]) + '\\n')\n",
        encoding="utf-8",
    )
    sleep_bin.chmod(0o755)

    return app, output, bin_dir, verify_log, sleep_log


def _run_dmg_script(
    app: Path, output: Path, bin_dir: Path, tmp_path: Path
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "TMPDIR": str(tmp_path),
    }
    return subprocess.run(
        ["/bin/sh", str(SCRIPT), str(app), str(output)],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )


def test_hdiutil_verify_retries_resource_temporarily_unavailable_then_succeeds(tmp_path: Path) -> None:
    transient = (
        'hdiutil: verify: unable to recognize "Avibe.dmg" as a disk image. '
        "(Resource temporarily unavailable)\n"
        "hdiutil: verify failed - Resource temporarily unavailable"
    )
    app, output, bin_dir, verify_log, sleep_log = _setup_fixture(
        tmp_path,
        [(1, transient), (1, transient), (0, "CRC32 OK")],
    )
    result = _run_dmg_script(app, output, bin_dir, tmp_path)

    assert result.returncode == 0, result.stderr
    assert verify_log.read_text(encoding="utf-8").splitlines() == [str(output)] * 3
    assert sleep_log.read_text(encoding="utf-8").splitlines() == ["5", "5"]
    assert "Resource temporarily unavailable" in result.stderr
    assert "CRC32 OK" in result.stdout


def test_hdiutil_verify_retries_resource_busy_then_succeeds(tmp_path: Path) -> None:
    app, output, bin_dir, verify_log, sleep_log = _setup_fixture(
        tmp_path,
        [(1, "hdiutil: verify failed - Resource busy"), (0, "verified")],
    )
    result = _run_dmg_script(app, output, bin_dir, tmp_path)

    assert result.returncode == 0, result.stderr
    assert verify_log.read_text(encoding="utf-8").splitlines() == [str(output)] * 2
    assert sleep_log.read_text(encoding="utf-8").splitlines() == ["5"]
    assert "Resource busy" in result.stderr
    assert "verified" in result.stdout


@pytest.mark.parametrize(
    "error_text",
    [
        "hdiutil: verify failed - checksum failed",
        "hdiutil: verify failed - corrupt image",
        "",
    ],
)
def test_hdiutil_verify_fails_immediately_on_non_transient_error(
    tmp_path: Path, error_text: str
) -> None:
    app, output, bin_dir, verify_log, sleep_log = _setup_fixture(
        tmp_path,
        [(1, error_text), (0, "should never be reached")],
    )
    result = _run_dmg_script(app, output, bin_dir, tmp_path)

    assert result.returncode == 1
    assert verify_log.read_text(encoding="utf-8").splitlines() == [str(output)]
    assert not sleep_log.exists()
    if error_text:
        assert error_text in result.stderr


@pytest.mark.parametrize(
    "mixed_output",
    [
        "note: transient Resource busy seen earlier\nhdiutil: verify failed - checksum failed",
        "hdiutil: verify failed - Resource busy\nhdiutil: verify failed - checksum failed",
    ],
)
def test_hdiutil_verify_fails_immediately_on_mixed_transient_and_hard_error(
    tmp_path: Path, mixed_output: str
) -> None:
    app, output, bin_dir, verify_log, sleep_log = _setup_fixture(
        tmp_path,
        [(37, mixed_output), (0, "should never be reached")],
    )
    result = _run_dmg_script(app, output, bin_dir, tmp_path)

    assert result.returncode == 37
    assert verify_log.read_text(encoding="utf-8").splitlines() == [str(output)]
    assert not sleep_log.exists()
    assert "checksum failed" in result.stderr


def test_hdiutil_verify_fails_immediately_when_filename_contains_resource_busy(tmp_path: Path) -> None:
    hard_output = (
        'hdiutil: verify: unable to recognize ".../Resource busy.dmg" as a disk image.\n'
        "hdiutil: verify failed - not recognized"
    )
    app, output, bin_dir, verify_log, sleep_log = _setup_fixture(
        tmp_path,
        [(1, hard_output), (0, "should never be reached")],
        output_name="Resource busy.dmg",
    )
    result = _run_dmg_script(app, output, bin_dir, tmp_path)

    assert result.returncode == 1
    assert verify_log.read_text(encoding="utf-8").splitlines() == [str(output)]
    assert not sleep_log.exists()
    assert "not recognized" in result.stderr


def test_hdiutil_verify_fails_after_three_persistent_transient_failures(tmp_path: Path) -> None:
    transient = (
        'hdiutil: verify: unable to recognize "Avibe.dmg" as a disk image. '
        "(Resource temporarily unavailable)\n"
        "hdiutil: verify failed - Resource temporarily unavailable"
    )
    app, output, bin_dir, verify_log, sleep_log = _setup_fixture(
        tmp_path,
        [(1, transient), (1, transient), (1, transient)],
    )
    result = _run_dmg_script(app, output, bin_dir, tmp_path)

    assert result.returncode == 1
    assert verify_log.read_text(encoding="utf-8").splitlines() == [str(output)] * 3
    assert sleep_log.read_text(encoding="utf-8").splitlines() == ["5", "5"]
    assert "failed transiently after 3 attempts" in result.stderr
