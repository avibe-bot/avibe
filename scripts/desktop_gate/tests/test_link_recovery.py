"""Check 5 with a closed PATH: no system sudo, pfctl, ps or network tools."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "check_link_recovery.sh"


class TestLinkRecovery(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for tool in ("bash", "dirname", "mkdir", "wc", "tr", "head", "tail", "rm", "sleep", "cat"):
            (self.root / tool).symlink_to(shutil.which(tool))
        self.stub("ps", "echo '101 /Applications/Avibe.app/Contents/MacOS/avibe-desktop'")
        self.ui = self.root / ".avibe/logs/vibe_ui.log"
        self.ui.parent.mkdir(parents=True)
        self.stub("ifconfig", 'test "$*" = -a || exit 1\nprintf "%s\\n" "$INTERFACES"\nexit "${IFCONFIG_RC:-0}"')
        self.stub(
            "sudo",
            """
echo "$*" >> calls
case "$*" in
  *"-f -") cat > rules; echo "$BREAK" >> "$UI" ;;
  *"-F all") echo "$RETURN" >> "$UI" ;;
esac""",
        )
        (self.root / "desktop.log").touch()

    def stub(self, name: str, body: str) -> None:
        path = self.root / name
        path.write_text(f"#!/bin/bash\n{body}\n")
        path.chmod(0o700)

    def check(self, interfaces: str, family: str = "ipv4", **overrides: str) -> subprocess.CompletedProcess:
        path = "direct path connection=2 phase=change selected="
        initial = f"{path}{family} scope={overrides.pop('scope', 'local')} client=desktop"
        ui = Path(overrides.get("AVIBE_GATE_INSTANCE_UI_LOG", self.ui))
        ui.write_text(initial + "\n")
        env = {
            "HOME": str(self.root),
            "PATH": str(self.root),
            "AVIBE_GATE_PYTHON": sys.executable,
            "AVIBE_GATE_GUEST_CONFIRM": "1",
            "AVIBE_GATE_USE_PFCTL": "1",
            "AVIBE_GATE_WORK_DIR": ".",
            "UI": str(ui),
            "AVIBE_GATE_DESKTOP_STDERR": "desktop.log",
            "AVIBE_GATE_BLOCK_DURATION_SEC": "0",
            "AVIBE_GATE_RECOVERY_TIMEOUT_SEC": "0",
            "INTERFACES": interfaces,
            "BREAK": f"{path}relay scope=none client=desktop",
            "RETURN": initial,
            **overrides,
        }
        return subprocess.run(
            ["/bin/bash", str(SCRIPT)], cwd=self.root, env=env, text=True, capture_output=True, timeout=10, check=False
        )

    def test_private_guest_still_blocks_and_lifts(self) -> None:
        result = self.check(
            "inet 127.0.0.1 netmask 0xff000000\n"
            "inet 192.168.64.2 netmask 0xffffff00 broadcast 192.168.64.255\n"
            "inet6 2001:db8::1 prefixlen 64"
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("192.168.0.0/16", (self.root / "rules").read_text())
        self.assertIn("-F all", (self.root / "calls").read_text())

    def test_private_ipv6_guest(self) -> None:
        result = self.check(
            "inet6 ::1 prefixlen 128\ninet6 fe80::1%en0 prefixlen 64 scopeid 0x4\ninet6 fd00::1 prefixlen 64",
            "ipv6",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("fc00::/7", (self.root / "rules").read_text())

    def test_unproven_local_requires_custom_commands_before_sudo(self) -> None:
        private = "inet 10.1.2.3 netmask 0xffffff00"
        for family, interfaces, overrides in [
            ("ipv4", "inet 203.0.113.5 netmask 0xffffff00", {}),
            ("ipv6", "inet6 2001:db8::1 prefixlen 64", {}),
            ("ipv4", private + "\ninet 203.0.113.5 netmask 0xffffff00", {}),
            ("ipv4", "inet 10.1.2.3 netmask 0xfe000000", {}),
            ("ipv4", private + "\ninet 10.1.2.3;echo-hostile netmask 0xffffff00", {}),
            ("ipv4", "", {}),
            ("ipv4", "inet 127.0.0.1 netmask 0xff000000", {}),
            ("ipv6", "inet6 fd00::1%$(echo-hostile) prefixlen 64", {}),
            ("ipv4", private, {"scope": "global"}),
            ("ipv4", private, {"IFCONFIG_RC": "1"}),
            ("ipv4", private, {"AVIBE_GATE_INSTANCE_UI_LOG": str(self.root / "other.log")}),
        ]:
            with self.subTest(interfaces=interfaces, overrides=overrides):
                result = self.check(interfaces, family, **overrides)
                self.assertFalse((self.root / "calls").exists(), result.stdout)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("custom block commands required", result.stdout)
                self.assertIn("AVIBE_GATE_NET_BLOCK_CMD", result.stdout)
                self.assertIn("AVIBE_GATE_NET_LIFT_CMD", result.stdout)
                self.assertNotIn("echo-hostile", result.stdout + result.stderr)

    def test_symlinked_default_log_does_not_prove_guest_ownership(self) -> None:
        self.ui.symlink_to(self.root / "other.log")
        result = self.check("inet 10.1.2.3 netmask 0xffffff00")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("custom block commands required", result.stdout)
        self.assertFalse((self.root / "calls").exists())

    def test_lone_lift_cannot_override_builtin_cleanup(self) -> None:
        result = self.check("inet 10.1.2.3 netmask 0xffffff00", AVIBE_GATE_NET_LIFT_CMD="true")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing_block_cmd", result.stdout)
        self.assertFalse((self.root / "calls").exists())

    def test_custom_commands_still_require_break_then_recovery(self) -> None:
        block_cmd = 'echo "$BREAK" >> "$UI"'
        lift_cmd = 'echo "$RETURN" >> "$UI"'
        for block, lift, passed in [("true", lift_cmd, False), (block_cmd, "true", False), (block_cmd, lift_cmd, True)]:
            with self.subTest(block=block, lift=lift):
                result = self.check("", AVIBE_GATE_NET_BLOCK_CMD=block, AVIBE_GATE_NET_LIFT_CMD=lift)
                self.assertFalse((self.root / "calls").exists())
                self.assertIn("path_restored", result.stdout)
                self.assertEqual(result.returncode == 0, passed, result.stdout + result.stderr)

    def test_initial_path_survives_more_than_200_unrelated_log_lines_and_rotation(self) -> None:
        path = "direct path connection=2 phase=open selected="
        initial = f"{path}ipv4 scope=local client=desktop"
        self.ui.with_name(f"{self.ui.name}.1").write_text(initial + "\n")
        self.ui.write_text("\n".join(f"2026-11-30 21:50:00,000 - vibe.ui_server - INFO - noise {i}" for i in range(250)) + "\n")
        env = {
            "HOME": str(self.root),
            "PATH": str(self.root),
            "AVIBE_GATE_PYTHON": sys.executable,
            "AVIBE_GATE_GUEST_CONFIRM": "1",
            "AVIBE_GATE_WORK_DIR": ".",
            "UI": str(self.ui),
            "AVIBE_GATE_DESKTOP_STDERR": "desktop.log",
            "AVIBE_GATE_BLOCK_DURATION_SEC": "0",
            "AVIBE_GATE_RECOVERY_TIMEOUT_SEC": "0",
            "AVIBE_GATE_NET_BLOCK_CMD": 'echo "$BREAK" >> "$UI"',
            "AVIBE_GATE_NET_LIFT_CMD": 'echo "$RETURN" >> "$UI"',
            "BREAK": "direct path connection=2 phase=change selected=relay scope=none client=desktop",
            "RETURN": "direct path connection=2 phase=change selected=ipv4 scope=local client=desktop",
        }
        result = subprocess.run(
            ["/bin/bash", str(SCRIPT)], cwd=self.root, env=env, text=True, capture_output=True, timeout=10, check=False
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("path_restored", result.stdout)
