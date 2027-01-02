# Computer use on macOS and Windows

Avibe can let agents observe and operate macOS and Windows x64 applications
through the desktop app. Computer use is off by default and is available only
while the Avibe desktop shell is running.

## Enable computer use

1. Install Avibe in `/Applications` or `~/Applications` and open it.
2. Open the Avibe application menu or tray menu.
3. Turn on **Computer Use**.
4. Follow the macOS prompts for **Accessibility** and **Screen & System Audio
   Recording**. Older macOS versions call the second permission **Screen
   Recording**.
5. Return to Avibe after granting access. Avibe silently checks the grants
   while it is active and every five seconds. If Screen & System Audio
   Recording is missing, Avibe opens that pane, and the menu item reads that
   Screen & System Audio Recording is needed: click **+** or drag Avibe into the list, then
   enable it. Avibe shows no extra alert of its own; **Settings → System →
   Computer Use** carries the full steps. Return to Avibe after both
   permissions are enabled; it observes the grant transition and starts
   computer use when the grants are available.
6. If macOS requires **Quit & Reopen**, or the same fixed app still reports a
   missing permission, quit and reopen that exact installed app without
   replacing or updating it, then turn **Computer Use** on.

### Settings guide

In the desktop app, **Settings → System → Computer Use** walks through the same
setup as three numbered steps: turn on Computer Use, allow Accessibility, and
allow Screen & System Audio Recording. Each step is marked done, current, or
not yet done from the live Computer Use status, and the current step carries
its action:

- **Turn on** turns Computer Use on, exactly like the tray or application menu
  switch. It never turns Computer Use off.
- Accessibility's **Open Settings** opens **Privacy & Security →
  Accessibility** directly. If Avibe is missing, click **+**, select the
  installed Avibe app, and enable it.
- Screen & System Audio Recording's **Open Settings** opens **Privacy &
  Security → Screen & System Audio Recording** directly. The step explains
  how to click **+** or drag the installed app into the list, then enable it.
  Neither **Open Settings** action requests permission or attempts a capture;
  opening a pane alone does not grant access.

While the page is visible it reads the status about every 1.5 seconds, so a
step turns done within seconds of macOS reporting the grant; it stops reading
while the page is hidden and reads again when it returns. **Recheck** remains
as a manual fallback. Accessibility comes first because the managed driver
checks it before Screen & System Audio Recording.

If macOS asks to **Quit & Reopen** after the Screen & System Audio Recording grant, choose it.
When Screen & System Audio Recording settings were opened from this page, the app quits
without asking whether to stop the Runtime: the Runtime keeps running, so Agent
turns in flight are not interrupted, and the relaunched app reconnects to it.
It then opens the
Settings guide again by itself (within 15 minutes of the request), and the page
picks up the new status. Outside that window, Quit asks as usual, and a later
launch is not redirected.

The Settings entry appears only in the Avibe desktop app. A browser tab or
phone that opens `/settings/computer-use` directly sees the same live steps
with a notice to complete them in the Avibe desktop app on the Mac; the
actions cannot run from a browser. When the host has no live desktop shell, it
sees a short notice that the page is available in the desktop app.

Avibe requests permissions when you turn the feature on, not when you press
**Open Settings**. That button only navigates; permission checks remain silent.
If the menu still reports that a permission is needed, open
**System Settings → Privacy & Security**, confirm that Avibe is enabled in both
permission panes, then use the off/on or quit/reopen recovery above. Merely
bringing the Avibe window to the front does not start a permission retry.

The native Computer Use control remains available if its optional state or
startup initialization cannot be opened. Avibe reports the failure in the
control and continues starting the rest of the desktop app; it does not make
the optional feature failure prevent Avibe from launching.

### Automatic recovery after a driver failure

If Computer Use was enabled but its driver previously timed out, exited, or
could not start or connect, reopening Avibe makes one automatic recovery
attempt after the service and existing permissions are available. It does
not ask for permissions again or turn on a feature you turned off.

After a failed recovery attempt, Avibe waits at least 30 seconds before the
second attempt and two minutes before the third. These later attempts run
only while the main Avibe window is visible and not minimized. Returning to
the app or opening Settings lets recovery continue; visibility is checked
at least every five seconds. An eligible failure reached while the app is
already running also receives delayed recovery using the same budget.

The status shows **Restarting the Computer Use driver…** while recovery is
pending or running, and returns to **Computer Use is ready** on success.
There are at most three automatic recovery starts per app launch, including
the initial attempt. Success does not refill that budget. If recovery fails
repeatedly, the status shows the final error and the next step: turn Computer
Use off and on, reopen Avibe, or follow the specific repair guidance.

Missing permissions, damaged assets, identity failures, and unclassified
health-check failures keep their existing guidance instead of automatically
restarting the driver. Permission setup and macOS **Quit & Reopen** continue
to work as described above.

Release builds are Developer ID signed with a fixed code identity, so macOS
keeps both grants across updates. An ad-hoc build (a manual build without
signing credentials, or a release from before signing) has a different identity
each time, so macOS may no longer apply the old grants; the first signed build
after one also needs them once more. Turn on the updated installed app in the
same two Privacy & Security panes. On some macOS 26 ad-hoc builds, ScreenCaptureKit can be
denied while macOS refuses to create the Screen & System Audio Recording row. Avibe opens the
pane and guides you to click **+** or drag the exact Avibe app into the list,
then enable it. This manual addition is the accepted Phase 1 workaround; it
does not prove that automatic registration succeeded. Avibe remains in **Needs
Permission** and does not keep retrying in the background until both grants
are available. If the exact fixed app still reports a missing permission after
the grant, use the Quit & Reopen recovery above without rebuilding it.

## Dialogs that need manual handling

If a Mac dialog blocks a window operation, the CLI and SDK ask once in the
same conversation for someone at the Mac to handle it. The notice is text
only. The person at the Mac makes the choice directly in the dialog.

With an original window handle in the SDK, the agent can wait up to 90 seconds
and read the same window again after confirming the dialog has closed. The
agent writes a check for what success looks like in that app, then uses the
fresh observation to decide whether to continue. Avibe posts a continuation
notice and admits the new observation for input only if that check reports
success. A denial, unclear result, or timeout leaves the task at the same
step. If the agent is using the plain CLI, handle the dialog and reply in the
same conversation when you are ready.

The CLI and SDK report `blocked_by_dialog` only when native evidence links
the dialog to the requested app or window. If that evidence is unavailable,
Avibe keeps the original diagnostic. A blocker diagnostic itself is for
observation only.

Computer Use does not control the Dock. To remove an icon, drag it out of the
Dock manually.

## Full desktop control

On macOS and Windows x64, the instance owner can turn on **Allow full desktop
control** in **Settings → Computer Use**, including from the owner's own remote
login. While it is on, any active Turn can use it, including requests from
another chat participant and scheduled runs. The Agent can observe all displays
(screenshots go to the model provider), move the real pointer, click or drag
across windows and displays by screen position (including dropping a drag onto
bare desktop), and type or press keys in the verified focused window.

Avibe's own windows are left out of the screenshots sent to the model: the
desktop app and the Vault, and in a browser the local Workbench (including its
Vault and Show pages), the addresses this Avibe is reached on, and every
`*.avibe.bot` / `*.avibe.tech` page. Everything else on screen is captured,
including a password manager if it is open. Blanking a browser page is best
effort: a page whose URL cannot be identified in time is shown. On macOS,
windows macOS cannot attribute to an app are also left out of the image.

Password fields, system prompts, and Vault approvals stay the user's to answer.
Full desktop control on Windows keeps Windows' ordinary-user boundary: elevated
administrator or higher-integrity windows are refused (`protected_window`), a
locked or unavailable desktop is refused (`desktop_unavailable`), and Avibe
never raises its own rights. You can turn full desktop control off at any time.
The switch prevents accidental activation and unauthorized changes via Avibe's
remote routes; it does not isolate agents that already run as the signed-in
user.

## Stop computer use

Turn off **Computer Use** in the native Avibe application or tray menu. This
stops the desktop driver and ends computer-use access for every current agent
session. Closing the Workbench window does not stop it because the tray keeps
the desktop shell running.

The Workbench shows one read-only Computer Use status line. It refreshes without
browser caching when the page opens, every five seconds, and when the window
becomes visible or focused. It reflects the native state and gives localized
guidance for a missing permission, a driver failure, damaged state, or an
unavailable desktop shell. Until Computer Use is ready, the desktop app adds a
**Finish in Settings** link to the Settings guide above. The line does not
expose internal reason codes, turn the feature on, or issue permission changes. The line appears only in the
desktop-managed macOS Runtime; a terminal-installed Avibe Runtime does not show
a native desktop control it cannot own.

## Windows

On a Windows x64 host, the Settings page shows a Windows card whose description
notes that display scaling, multiple monitors, and input methods may not work as
expected. The card carries one **Computer Use** switch in its header that turns
the feature on and off, like the tray item. The switch shows the opt-in the server
reports (`enabled`); the status below the card says whether Computer Use is
ready. A change holds the switch until a status read that began after the
change reports it, for at most 15 seconds; a failed or unconfirmed change
returns to the reported value with a note. When the opt-in cannot be read,
the page shows no switch. A desktop app that can only turn Computer Use on
shows the switch locked when on and points to the tray to turn it off.
Windows has no Accessibility or Screen & System Audio Recording grants, so the macOS
permission steps, **Open Settings** actions, and Quit & Reopen guidance never
appear there. Below the status line, the instance owner also sees the
**Allow full desktop control** switch row described above. The page also states that:

- Agents operate ordinary apps running under the user's Windows account.
- App windows running as administrator are refused, and the Agent says so;
  Avibe never raises its own rights. This differs from Avibe itself running
  as administrator, which keeps Computer Use unavailable until Avibe is
  reopened normally.
- The Agent starts a desktop app only from the absolute path of its `.exe`,
  which it finds through the app's registered install information, and it
  never launches by name. Store apps, apps it cannot reliably locate, links,
  and files that open in their default app are opened by the user; the Agent
  asks, then continues in that window.
- Turning Computer Use off, quitting Avibe, or Avibe closing unexpectedly
  stops the driver and ends any action in progress; apps the user opened stay
  open.

The host comes from the server: the status endpoint reports `host_platform`
(`macos`, `windows`, `linux`, or `unknown`). A browser on any OS therefore
describes the Runtime's host, and the desktop app only decides whether the
page's actions can run. A server without the field is an older macOS-only
release, and the page keeps the macOS guide. A Windows host that reports
Computer Use unsupported shows the unsupported notice in Windows terms. The Home **Getting started** item reads the same field and
on Windows asks to turn Computer Use on instead of granting permissions.
`host_platform` describes the host only; it never turns Computer Use on.

## Agent CLI and Skill

Agents use Computer Use through the Controller-owned CLI and the built-in
on-demand `computer-use` Skill. The Skill is advertised only while Avibe
Desktop is running:

```text
vibe computer observe session
vibe computer cursor theme --arg theme_id=cua.default
vibe computer observe apps
vibe computer observe windows
vibe computer observe window --arg pid=123 --arg window_id=456 --output /tmp/window.png
vibe computer click --arg pid=123 --arg window_id=456 --arg x=120 --arg y=80
vibe computer activate --arg pid=123 --arg window_id=456
```

The CLI runs only from an active Avibe Agent Turn. It takes the caller Session
from the Agent environment, and the Controller checks that Session against its
own live active-Turn registry. Turn IDs are not exported or accepted as
capabilities. An Agent cannot choose a different Session or pass a driver
`session` value. Requests use the existing Controller and `ComputerUseServer`
checks: observe-first, exact window targets, target-scoped mutation locks, and
native state/admission checks. Driver state is keyed by Avibe Session and
survives Turn boundaries until the Session is ended or archived.

`observe session` reports whether window control and whole-desktop control are
available right now and lists what is missing — the Computer Use or **Allow full
desktop control** switch, which macOS permission (`accessibility` or
`screen_recording`, read from the live driver's `health_report`), or a locked /
unavailable console (`screen_locked` / `desktop_unavailable`). It queries the
same admission gates that enforce real observation and input calls rather than
forwarding the driver's deprecated legacy session-escalation fields.
`cursor theme` changes the Session's overlay, not the real pointer, and whether
the overlay is shown stays with the person. No new screen or input permission
is requested.

The Desktop shell enables these commands only when the Runtime it
connects to advertises the `session-display-v1` profile; the Runtime bundled
with the same Desktop always does. A separately installed Runtime without that
profile keeps the tool list it was released with: on macOS the shell reads its
version once, uses the menu-capable list for every published menu-approved
release (3.2.12rc1–rc15, 3.2.12, 3.2.13rc1–rc8) and the released
29-tool list otherwise; on Windows every released Runtime uses the 29-tool
list. In those combinations `observe apps` works and the newer commands report
`unknown_tool`. A Runtime version the shell cannot read or does not recognize
also gets the 29-tool list. An older Desktop used with a new Runtime reports
`desktop_older_than_service` for a tool supplied by the Runtime but absent from
that Desktop snapshot; a tool supplied by neither side remains `unknown_tool`.

Input uses background delivery by default and leaves the frontmost window and
pointer alone. When an application ignores background input, the agent can
repeat that action with `delivery_mode: "foreground"`: the driver briefly
fronts the exact window, acts, and restores the previous frontmost window.
`vibe computer activate` (`activate()` in the SDK) brings one exact window to
the front and leaves it there. Neither asks for confirmation per action.

The Skill treats readiness as observable state: the target window exists, it
is stable across observations, and its screenshot or accessibility tree is
usable. It does not wait a fixed time after launching an application.
Irreversible external effects, such as sending, paying, or deleting, have the
agent verify the state, end the Turn and ask the user in ordinary words, then
verify again and act only if they agree.

`observe window` and `zoom` can write screenshots to a caller-selected path.
Human output includes accessibility state and element tokens when available;
`--json` returns the structured service response. The CLI reports `off`,
`needs_permission`, `needs_runtime`, `starting`, `error`, `unavailable`,
`target_busy`, and safety rejections instead of retrying automatically.

## Select a local file on macOS

In an app's Open panel, an active Agent Turn can select one readable regular
file on the Mac with a compatible Computer Use driver. Use an absolute path.
File selection also works with full desktop control off. For example, put a
video in Downloads:

```sh
vibe computer select-file --arg pid=123 --arg window_id=456 --arg path=/Users/you/Downloads/clip.mp4
```

Use the original app window's IDs. In a Computer Use script, use
`await win.activate()` before opening the picker. The CLI returns
`handoff_unverified` once the picker has closed after handing the file to the app.
The picker must be in the foreground and in list view when selection starts. In a script,
`win.selectFile(path, {readBack})` can return `confirmed` if `readBack` sees the
expected result in a fresh observation of the original window and returns
`"ready"`. If application readback is unavailable, check the app before trying
again. If a person will handle an Open panel, use `win.waitForDialog(readBack)`
to send the notice and check the original window after they finish. A file
selection can start a draft upload immediately. The user handles sign-in and
final publication.


## Remote and unattended use

Any Agent Turn can use Computer Use while it is on, including Turns started
from an IM channel, a scheduled task, or another Agent. Who may start a Turn is
decided by Avibe's general message-ingress rules, which are not a Computer Use
control. There is no approval prompt for each click, keystroke, or window
activation. Keep computer use off when you do not want remote or unattended
sessions to access desktop apps.

### Same-user local trust boundary

Computer Use is a cooperative control for Avibe's local Agent processes. The
Controller IPC endpoint and driver socket are reachable by other processes
running as the same macOS user. A same-user local process that discovers those
paths can call the driver directly and bypass the Python-layer
`observe_first`, window-target, and target-lock checks. Those checks govern
Avibe-owned callers; they cannot constrain an arbitrary local same-user
process. Keep the macOS account and local process environment trusted when
Computer Use is enabled.

## macOS limits

- The Mac must be logged in and unlocked for input. A locked Mac cannot be
  driven.
- A window screenshot may still contain an application's contents while the
  Mac is locked. Do not treat locking the screen as a way to hide app contents
  from an already authorized computer-use session.
- Background input asks the driver to leave focus and the physical pointer in
  place. Foreground input and window activation change the frontmost window,
  and a foreground pixel action moves the pointer. Some applications can also
  activate themselves in response to their own controls or operating-system
  behavior.
- Computer use does not operate elevated or otherwise inaccessible targets.
  The agent should report the limitation instead of repeatedly retrying.
