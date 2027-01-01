# Upgrading

## Stable launchers

`vibe upgrade` and the installers activate a new version by repointing every
stable `vibe` launcher that already selects an Avibe install on this machine:
the one you ran, every `vibe` on `PATH`, uv's tool bin directory, and the
installer locations `~/.local/bin`, `~/bin`, `/usr/local/bin` and
`/opt/homebrew/bin`. A launcher that points anywhere else, such as a separate uv
tool environment or a wrapper script, is never changed. A launcher is managed
only under the name its install exports, `vibe` or `vibe.exe` on Windows, so an
alias under any other name is left alone.

A root install has one supported launcher: `/usr/local/bin/vibe`. The installer
chooses it when run as root even if another directory on `PATH` already holds a
`vibe`, and later upgrades keep that other launcher on the same version.

If a launcher cannot be moved, for example because it is not writable,
`vibe doctor` fails and lists each launcher with its version. Run
`vibe doctor repair stable-launchers` to point all of them at the newest
installed version, or at the most recent install when two share a version. A
launcher that another installer replaced in the meantime is left as it is, and
the repair fails if the launchers still disagree afterwards. When two different
installs tie as the last activation, the repair cannot choose between them: it
changes nothing and asks you to run the installer again, whose new install moves
every launcher. `vibe doctor` still lists the split, and the downgrade check
below treats neither install as older. On Windows, the launcher you run the repair
from cannot be replaced while it runs, so the repair moves every other launcher
and names the launcher to run it from again.

`vibe start` and `vibe restart` refuse to run an install older than the last
activated one and name the launcher to run instead. An earlier install of the
same version, such as one a reinstall left behind, counts as older; an install
whose version cannot be read never does. Pass `--allow-downgrade` to
run the older build on purpose. Bare `vibe`, which systemd and launchd use, and
the desktop app only warn, so a supervised service still comes up. While the
running service is older than the last activation, `vibe status` includes a
`generation_downgrade` object and `vibe doctor` warns; restart through the named
launcher to run the new version. Rerunning `install.sh` (without `--restart`,
which is POSIX-only) or `install.ps1` while a script-managed Avibe service is
already running updates the launcher without restarting the service and prompts
you to run `vibe restart`. Use the command printed by the installer: it names
the launcher when `vibe` would select another version and includes the home
when you supplied `AVIBE_HOME`. Restarting briefly interrupts running tasks.

## Upgrading a pip install to a higher Python version

When an official release requires a newer Python version than the interpreter
running an existing POSIX `pip` installation, `vibe upgrade` and the Web UI
stop before modifying the install and report the required Python version. Your
current version keeps working.

To update on macOS or Linux, run the official stable installer from a terminal
as the **same OS user**:

```bash
bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --restart'
```

- Leave any active virtual environment (`deactivate`) before running the
  command.
- If this Avibe uses a custom `AVIBE_HOME`, set the same `AVIBE_HOME` in that
  shell.
- Running the command with `--restart` restarts Avibe once after activation and
  interrupts any work in progress.
- The installer creates a separate managed environment and repoints the stable
  `vibe` launcher to it; the older `pip` environment stays separate and is not
  upgraded in place.
- If you wrote a systemd unit whose `ExecStart` points directly at the old
  virtual environment, it will still run the old version when the computer
  restarts; update its `ExecStart` to the new stable `vibe` launcher separately.

## Windows 3.2.5 launcher recovery

The released Windows 3.2.5 client can fail during `vibe.exe upgrade` with
`[WinError 5] Access is denied`: it tries to replace the launcher while that
launcher is still running. Repeating the same command does not fix its identity
check. From a separate PowerShell terminal, rerun the official installer:

```powershell
irm https://avibe.bot/install.ps1 | iex
```

This preserves Avibe's user data and configuration. Alternatively, use the
**Python interpreter from the existing Avibe installation** (not an unrelated
system Python) to run the unchanged 3.2.5 module entry point:

```powershell
& 'C:\path\to\Avibe-environment\Scripts\python.exe' -m vibe upgrade
```

Replace the example interpreter path with your actual Avibe environment path.
The module is `vibe`, **not** `vibe.cli`. If the service is running, the upgrade
arranges a restart; restarting interrupts active sessions, so use an external
terminal and choose an appropriate time.

The 3.2.6 client normalizes the Windows executable path, including uv's omitted
`.exe` suffix, and defers replacement until the invoking command exits. This
fix enables subsequent upgrades; it cannot repair the code already running in a
3.2.5 client. After a deferred upgrade exits, allow activation to finish before
running another `vibe` command; the upgrade prints its activation log location.

## Memory removal

Avibe no longer includes the optional Memory product. Upgrading does not delete
existing Memory data under `~/.avibe/memory` or the legacy `~/.vibe_remote/memory`
path. The old `memory` configuration is ignored, and the new service does not
start a Memory sidecar.

### From an official release

Use `vibe upgrade` to install the next published official release. If Avibe is
running, this command arranges the service and Web UI restart; if it is stopped,
the new version takes effect on the next start.

Starting with **3.2.6**, releases no longer include the `avibe-memory`
compatibility wheel. The released **v3.1.0** updater requests that wheel when
Memory is enabled or its companion package is installed. Upgrading that install
directly to 3.2.6 or later fails its preflight **before changing the installation**.
Reinstall with the official install script instead:

```bash
bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --launch'
```

For a uv tool installation, you can instead replace it with the current core:

```bash
uv tool install --force avibe-os
```

Do not add `[memory]` or `--with avibe-memory`; specify any other extra packages
you still need again. For the uv command, stop the old service before replacing
the tool, then start Avibe and check `vibe status`. Stopping Avibe interrupts
active sessions, so do this from a separate terminal if your session runs inside
Avibe. Reinstallation preserves existing Memory data and the new service ignores
the obsolete configuration. Releases from v3.1.1 onward already removed Memory;
the current `vibe upgrade` does not request this wheel. Compatibility assets on
previously published releases remain untouched.

### From a GitHub-only pre-release (`gh-vX.Y.ZrcN`)

For a pre-release-to-pre-release update, download the **`avibe_os-*.whl` core
wheel** from the target tag's GitHub Release. Replace the existing uv tool using
that downloaded wheel, for example:

```bash
uv tool install --force "/path/to/downloaded/avibe_os-<version>-py3-none-any.whl"
```

Replace the example path with the actual wheel path. Do not add `[memory]` or
`--with avibe-memory`. This command rebuilds the tool environment from the wheel
and drops the old Memory package; specify any other extra packages you still
need again. Older pre-release `vibe upgrade` commands may instead try to resolve
a Memory package from the package index, so do not use them to move between
GitHub-only pre-releases.

`uv tool install` replaces the installed files but does not switch an already
running Avibe service to the new code. Stop the old service before replacing the
tool, then start Avibe and check `vibe status`. Stopping Avibe interrupts active
sessions; perform this from a separate terminal if your current session runs
inside Avibe. Existing Memory data is not part of the uv tool environment and
remains in place.
