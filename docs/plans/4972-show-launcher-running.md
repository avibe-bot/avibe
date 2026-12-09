# Show Mac App: keep the launcher running while its window is open (#4972)

## Goal

A Show installed as a Mac App (#4623) should look like a running app while its
window is open: a running dot in the Dock, an item in ⌘Tab, and a Dock click
that brings back the window it already has. Nothing about signing, TCC, or the
registry-key-only launcher changes, and no new permission prompts appear.

## Design

The launcher (`desktop/show-entry/main.swift`) still opens only
`avibe://show-entry/<key>` in the exact Avibe application that created it.

- **Launcher stays.** After a successful open the launcher keeps running instead
  of quitting. If the open reports no host process to watch, it quits as before.
- **Host watch.** The launcher watches the Avibe process that took the link
  (`HostWatch`: a process-exit source). A crash, a quit, and a managed handover
  all end that process, so the launcher quits by itself; no message is needed.
- **Avibe ends the launcher.** Avibe records which windows each entry's
  launcher follows (`show_entry::Followed`). A launcher for key K is wanted only
  while K has a followed window or K's delivery is still pending. When neither
  holds (last window retired or destroyed, open failed or expired, delivery
  replaced or cleared, window taken over by another entry), Avibe
  force-terminates that launcher, matched by bundle identity
  `bot.avibe.show.<key>` and its recorded host. The decision is re-checked on
  the main thread right before the signal, so a key re-sent in between keeps its
  launcher. A same-user process signal needs no permission prompt.
- **Focus hand-off.** On a Dock click or ⌘Tab the launcher yields activation to
  Avibe (macOS 14+) and re-sends its key without activating. Avibe brings the
  followed window forward and activates itself in one step, without first
  raising the main window. A Dock click (activation plus reopen) hands off once;
  a reopen on a launcher that kept activation is not a no-op (`HandOff`).
- **Existing entries.** Entries record their launcher build
  (`AvibeLauncherDigest` in `Info.plist`). At startup Avibe offers each recorded
  entry to this build's installer, which replaces only an outdated launcher
  program and reseals the entry the same ad-hoc way. Key, name, icon, receipt,
  and bundle identity stay the same. It never creates an entry. An entry made by
  an earlier Avibe works as before until this first refresh.
- **App Management.** Entries are ad-hoc signed, so macOS App Management does
  not protect them. On 2026-12-06 (macOS 27.2.1), a probe wrote to a launched,
  ad-hoc-signed bundle with no prompt and no EPERM. The real-install smoke still
  watches for a "prevented from modifying apps" notice. If a refresh is refused,
  it fails quietly and the entry keeps its old behavior.
- **Downgrade (known).** A refreshed entry carries the new launcher. Under an
  older Avibe, nothing ends that launcher when the window closes, so its dot
  stays until that Avibe quits (the host watch still works). Opening and
  focusing are unaffected.

## Rules

1. **Two windows of one Show.** A launch reuses the Show's existing window, so a
   launcher normally follows one window. If an entry follows several windows
   (for example, one it opened and an existing one it later brought forward),
   its launcher keeps running until the last one closes. Activation brings
   forward the most recent window it opened or focused. A window follows only
   the entry that last claimed it.
2. **Instance switch.** Switching instances closes that instance's Show
   windows. Each destroyed window leaves its entry, so each launcher quits and
   its dot disappears. Clicking the Show later takes the ordinary path for that
   entry's instance.
3. **Quit from the Dock.** Quitting the launcher only detaches it: the Show
   window stays open. Closing a window is a choice made in that window, and its
   own unsaved-changes confirmation belongs there, not in a Dock menu. The next
   Dock click starts the launcher again. Because Avibe still follows that window,
   the click brings it forward instead of opening another, and the launcher
   follows it again.
4. **Windows open without a launcher.** The desktop app restores only the
   main window's frame after a restart (`tauri_plugin_window_state` is filtered to
   `main`), so no Show window comes back after a restart, and none is left
   without its launcher. A Runtime change that keeps a Show window open also keeps
   its launcher, while one that closes the window ends it (rule 2). The only
   launcher-less Show window is one opened from inside Avibe. Avibe does not start
   a launcher for it: that would need a new path in which Avibe launches apps in
   `~/Applications/Avibe Shows`, and a Dock icon would appear that the user did
   not open. The first click on that Show's Dock icon reuses the window, and the
   launcher follows it from then on.
5. **Pending open.** While Avibe is still preparing the window (startup,
   sign-in, App Lock), the launcher keeps running: the user asked for that Show.
   If the delivery fails, expires (5 minutes, enforced by a timer even when
   nothing else wakes the delivery; App Lock defers it), or is replaced by
   another entry, the launcher quits.

## Validation

- `cargo test --lib launcher_lifetime` covers following rules 1–3 and 5.
- `cargo test --test show_entry_launcher` compiles `Lifecycle.swift` with
  `LifecycleTests.swift`. It covers host crash, quit/handover, and an
  already-exited host, as well as Dock-click/⌘Tab hand-off decisions.
- `cargo test --test show_entry_launcher` also runs the real installer on a
  synthetic entry with no launcher record (an earlier Avibe's entry). The refresh
  restores the record and keeps identity, name and icon. A current entry is left
  untouched, and a refresh never creates an entry.
- `python3 desktop/scripts/test-show-entry.py <launcher>` still passes unchanged.
- Real-install smoke (Agent, on the acceptance package) for the issue's five
  acceptance points.
