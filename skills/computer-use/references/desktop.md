# Whole desktop: details

```js
const frame = await computer.desktop.observe();
// displays: [{ id: 1, bounds: { x: 0, y: 0, width: 1512, height: 982 }, width_px: 3024, height_px: 1964, screenshot_path }]
// windows: front to back, bounds in screen coordinates; focus: [pid, window_id] that gets keys, or null
await computer.desktop.input(frame.frame_id, { kind: "click", point: { display_id: 1, x: 1200, y: 800 } });
```

- **Point.** Read `point` (and `drag` `from`/`to`) from the display's PNG in
  pixels, origin top left. From `bounds`: pixel x = (x − bounds.x) × width_px
  ÷ bounds.width, likewise y. Pointer input moves the real pointer to the
  first window in `windows` at that point; bare desktop is refused for clicks,
  moves, and drag `from` (drag `to` may land on bare desktop on both macOS and
  Windows).
- **Hidden.** Images omit Avibe's own windows, browser windows showing an
  Avibe page in any pane, and (on macOS) the menu bar (no image when nothing
  else is on screen). An omitted window stays in `windows` with an empty
  `title` and still takes input within its bounds.
- **One frame, one input.** A frame lasts 60s, only the Session's latest
  counts, and an input spends it: observe before every action.
  `effect: "unverifiable"` means sent, not done; observe to check.
- **Actions.** `click`, `double_click`, `right_click`, and `move` take a
  `point`. `drag` takes `from` and `to` (each with `display_id`), optional
  `button` (`"left"` default, `"right"`, `"middle"`), `steps` (1–200, default
  20), and `duration_ms` (0–10000, default 500). Keys go to `focus`, which
  must match the observed window: `{ kind: "key", key: "return" }` (or escape,
  tab, delete, up, a letter), `{ kind: "hotkey", key: "a", modifiers: ["cmd"] }`
  (1–4 modifiers: `cmd`, `shift`, `option`, `ctrl`, `fn` on macOS; `ctrl`,
  `shift`, `alt`, `win` on Windows; not window tools' `keys`), and
  `{ kind: "type", text: "Quarterly notes" }` (1–64 chars; stops if that
  window or its title changes). Shortcuts may do nothing; observe to check.
- **Apps.** `app.launch()` (macOS; `.exe` path on Windows per `SKILL.md`)
  does not guarantee focus or a window. Click a window or call
  `await win.activate()`, then confirm `focus`. To discard a draft, click its
  close button, observe, and click **Delete** or **Don't Save**. After an
  app's last window closes, check `focus` before typing.

The CLI takes the same objects. `--output` writes `display-<id>.png` per
display into a fresh directory (existing files fail), listed in
`screenshot_paths`; without it, images are base64 in JSON.

```text
vibe computer observe desktop --output /tmp/desk-1 --json
vibe computer desktop-input --args-json '{"frame_id":"6f1e2d3c-4b5a-4c7d-8e9f-0a1b2c3d4e5f","action":{"kind":"click","point":{"display_id":1,"x":1200,"y":800}}}' --output /tmp/desk-2 --json
```

Refusals carry `code` and `dispatched` (`false`: nothing sent; `null`: some
may have been). The CLI exits 1 and, with `--json`, prints no next step:

- `desktop_mode_disabled`: switch is off; only the owner turns it on.
- `desktop_target_changed`: decide from the fresh frame (`observation` in JS),
  or observe again if absent.
- `desktop_target_unverified`: bad action, text too long, point off-image or
  on bare desktop (except drag `to`), or no focused window for keys; fix and
  observe again.
- `desktop_input_failed`, `desktop_worker_failed`: input may be partly sent;
  observe first.
- `target_busy` (or `desktop_busy`): another Computer Use call holds the
  desktop; observe once it ends.
- `desktop_scene_unavailable`: ask the user to check Computer Use (and macOS
  permissions on Mac; Windows has none), then observe again.
- `protected_window` (Windows): administrator or higher-integrity window;
  report it and never elevate or work around it.
- `desktop_unavailable` (Windows): desktop locked or disconnected; ask the
  user to unlock or reconnect and stop.
- `administrator_runtime_refused` (Windows): Avibe runs as administrator; ask
  the user to reopen Avibe normally and stop.
- `desktop_audit_unavailable`: Avibe cannot record input; stop and tell the
  user.
