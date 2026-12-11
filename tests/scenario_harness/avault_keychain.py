"""A fake avault for the one-time macOS Keychain authorization contract.

Contract (avault 0.1.8+, avault/docs/DESIGN.md "Keychain authorization"): a call
that needs the user's approval exits 77 (one-shot) or sends
``code: keychain_authorization_required`` (resident agent); only
``avault key authorize`` may show the dialog. Older avault exits 70 for every
failure and has no ``key authorize``. The fake is a POSIX-sh script whose
behavior follows files in its state directory, so no real avault, Keychain, or
``~/.local/bin`` is ever touched. Suites that forbid real processes bind it in
process instead, with the same state and answers.
"""

from __future__ import annotations

import base64
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

_UNAUTHORIZED = "avault: failed to read master key from Keychain: run `avault key authorize` in a logged-in session"


@dataclass(frozen=True)
class FakeAvault:
    script: Path
    state: Path
    version: str
    unauthorized_status: int

    def calls(self) -> list[str]:
        """Every invocation's arguments, without the ``--store`` prefix."""
        path = self.state / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def flag(self, name: str, present: bool = True) -> None:
        """``authorized`` lets it read the master key; ``deny`` makes ``key authorize``
        fail as a refused dialog does; ``hold`` keeps it waiting for ``release``."""
        path = self.state / name
        if present:
            path.touch()
        else:
            path.unlink(missing_ok=True)

    def bind_in_process(self, monkeypatch) -> None:
        """Answer this avault's ``version``, ``pubkey``, ``key authorize`` and
        ``system seal``/``unseal`` without a process.

        Same state and answers as the script, minus ``hold``. Any other command
        still reaches the suite's own ``subprocess.run``, so its guard stands.
        """
        outer = subprocess.run

        def run(argv, *args, **kwargs):
            if not argv or str(argv[0]) != str(self.script):
                return outer(argv, *args, **kwargs)
            command = list(argv[1:])
            if command[:1] == ["--store"]:
                command = command[2:]
            with (self.state / "calls").open("a") as calls:
                calls.write(" ".join(command) + "\n")
            status, stdout, stderr = self._answer(command, kwargs.get("input"))
            if kwargs.get("text"):
                stdout = stdout.decode() if isinstance(stdout, bytes) else stdout
                stderr = stderr.decode() if isinstance(stderr, bytes) else stderr
            else:
                stdout = stdout.encode() if isinstance(stdout, str) else stdout
                stderr = stderr.encode() if isinstance(stderr, str) else stderr
            return subprocess.CompletedProcess(argv, status, stdout, stderr)

        monkeypatch.setattr(subprocess, "run", run)

    def _answer(self, command: list[str], stdin_data: bytes | str | None = None) -> tuple[int, bytes | str, str]:
        authorized = (self.state / "authorized").exists()
        if command == ["version"]:
            return 0, f"avault {self.version}\n", ""
        if command == ["pubkey"]:
            if not authorized:
                return self.unauthorized_status, "", _UNAUTHORIZED
            return 0, '{"public_key":"pk","fingerprint":"fp"}', ""
        if command == ["key", "authorize"]:
            if (self.state / "deny").exists():
                return 70, "", "avault: Keychain read failed: User canceled the operation."
            self.flag("authorized")
            return 0, '{"ok":true}', ""
        if len(command) == 4 and command[0] == "system" and command[2] == "--key":
            operation, key = command[1], command[3]
            if not authorized:
                return self.unauthorized_status, "", _UNAUTHORIZED
            raw = stdin_data.encode() if isinstance(stdin_data, str) else (stdin_data or b"")
            if operation == "seal":
                envelope = {
                    "domain": "system",
                    "key": key,
                    "ciphertext": base64.b64encode(raw).decode("ascii"),
                }
                return 0, json.dumps(envelope).encode("utf-8"), ""
            if operation == "unseal":
                try:
                    envelope = json.loads(raw.decode("utf-8"))
                except (UnicodeError, ValueError):
                    return 70, "", "avault: invalid system envelope"
                if envelope.get("domain") != "system" or envelope.get("key") != key:
                    return 70, "", "avault: system envelope mismatch"
                return 0, base64.b64decode(envelope["ciphertext"]), ""
        return 70, "", f"avault: fake has no in-process answer for {' '.join(command)}"


def make_fake_avault(root: Path, *, version: str = "0.1.8", unauthorized_status: int = 77) -> FakeAvault:
    state = root / "avault-state"
    state.mkdir(parents=True)
    script = root / "avault-bin" / "avault"
    script.parent.mkdir(parents=True)
    unauthorized_message = _UNAUTHORIZED.replace("`", "\\`")
    script.write_text(
        f"""#!/bin/sh
STATE="{state}"
[ "$1" = "--store" ] && shift 2
echo "$*" >> "$STATE/calls"
unauthorized() {{
  echo "{unauthorized_message}" >&2
  exit {unauthorized_status}
}}
case "$1" in
  version) echo "avault {version}"; exit 0 ;;
  pubkey)
    [ -f "$STATE/authorized" ] || unauthorized
    echo '{{"public_key":"pk","fingerprint":"fp"}}'; exit 0 ;;
  key)
    if [ "$2" = "authorize" ]; then
      if [ -f "$STATE/hold" ]; then while [ ! -f "$STATE/release" ]; do sleep 0.02; done; fi
      if [ -f "$STATE/deny" ]; then echo "avault: Keychain read failed: User canceled the operation." >&2; exit 70; fi
      touch "$STATE/authorized"; echo '{{"ok":true}}'; exit 0
    fi ;;
  deliver)
    shift 2
    [ "$1" = "--" ] && shift
    cat > /dev/null
    [ -f "$STATE/authorized" ] || unauthorized
    "$@"; exit $? ;;
esac
exit 70
"""
    )
    script.chmod(0o755)
    return FakeAvault(script=script, state=state, version=version, unauthorized_status=unauthorized_status)


def use_fake_avault_on_mac(monkeypatch, root: Path, **options) -> FakeAvault:
    """Point Avibe at a fake avault on a Mac with a desktop session and no attempt in flight."""
    from core import avault_verification
    from vibe import api, avault_authorization

    avault = make_fake_avault(root, **options)
    monkeypatch.setattr(api.platform, "system", lambda: "Darwin")
    # The desktop session is pinned, so the host's real session is never probed.
    monkeypatch.setattr(api, "macos_login_session_state", lambda **_kwargs: "healthy")
    monkeypatch.setattr(api, "_resolve_avault_cli_path", lambda: str(avault.script))
    monkeypatch.setattr(api, "_probe_avault_version", lambda path: avault.version if path == str(avault.script) else None)

    def _fake_prepare_launch(*, min_version: str | None = None, **_kwargs):
        resolved = api._resolve_avault_cli_path()
        if not resolved:
            raise avault_verification.AvaultVerificationError("no verified avault binary found")
        if min_version is not None and not avault_verification.version_at_least(avault.version, min_version):
            raise avault_verification.AvaultVersionTooOldError(
                f"avault {avault.version} is older than required {min_version}",
                actual_version=avault.version,
                minimum_version=min_version,
            )
        return avault_verification.VerifiedAvaultLaunch(
            exec_path=resolved,
            exec_dir=str(Path(resolved).parent),
            source_path=resolved,
            resolved_source_path=resolved,
            version=avault.version,
            sha256="0" * 64,
            size=Path(resolved).stat().st_size,
            target="macos-arm64",
        )

    monkeypatch.setattr(avault_verification, "prepare_verified_avault_launch", _fake_prepare_launch)
    monkeypatch.setattr(avault_authorization, "_ATTEMPT", None)
    return avault
