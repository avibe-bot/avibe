# Whole desktop on Mac: details

```js
const frame = await computer.desktop.observe();
// displays: [{ id: 1, bounds: { x: 0, y: 0, width: 1512, height: 982 }, width_px: 3024, height_px: 1964, screenshot_path }]
// windows: front to back, bounds in screen points; focus: [pid, window_id] that gets keys, or null
await computer.desktop.input(frame.frame_id, { kind: "click", point: { display_id: 1, x: 1200, y: 800 } });
```

- **Point.** Look at the display's PNG first; `point` is in its pixels, origin
  top left. From screen points on the display whose `bounds` contain them:
  pixel x = (x − bounds.x) × width_px ÷ bounds.width, likewise y. So a window
  at `{ x: 200, y: 100, width: 800, height: 600 }` has its centre at
  (1200, 800) above. Pointer input moves the real pointer and lands on the
  first window in `windows` containing the point; bare desktop has none and is
  refused.
- **Hidden.** Images leave out the menu bar, Avibe's own windows, and browser
  windows showing an Avibe page in any pane (no image at all when nothing else
  is on screen). A left-out window stays in `windows` with an empty `title`
  and still takes input inside its bounds, whatever the image shows there.
- **One frame, one input.** A frame lasts 60 seconds, only the Session's latest
  counts, and an input spends it: observe before every action.
  `effect: "unverifiable"` means sent, not done; observe to check.
- **Actions.** `click`, `double_click`, `right_click`, and `move` take a
  `point`. Keys go to the `focus` window, which must still be the observed
  one: `{ kind: "key", key: "return" }` (or escape, tab, delete, up, a
  letter), `{ kind: "hotkey", key: "s", modifiers: ["cmd"] }` (1–4 of cmd,
  shift, option, ctrl, fn; not the window tools' `keys`), and
  `{ kind: "type", text: "Quarterly notes" }` (1–64 characters). Typing
  rechecks that window, title included, before each character and stops at
  the first change. Keys are posted to the app's process and may do nothing
  for a menu shortcut; observe to check.
- **Apps.** `app.launch()` opens an app in the background, with no promise of
  focus, a window, or an empty document. Bring a window forward by clicking it
  or with `await win.activate()`, then confirm it in `focus`. To discard a
  document you created, click the window's close button (a shortcut such as
  Cmd+W may do nothing), observe, and click **Delete** or **Don't Save** where
  the image shows it. After an app's last window closes, the next key goes to
  whichever app has focus then: check `focus` first.

The CLI takes the same objects. `--output` writes one `display-<id>.png` per
display into the directory, listed in `screenshot_paths`; use a fresh
directory, since an existing `display-<id>.png` is never overwritten and fails
the call. Without it the JSON carries the images as base64.

```text
vibe computer observe desktop --output /tmp/desk-1 --json
vibe computer desktop-input --args-json '{"frame_id":"6f1e2d3c-4b5a-4c7d-8e9f-0a1b2c3d4e5f","action":{"kind":"click","point":{"display_id":1,"x":1200,"y":800}}}' --output /tmp/desk-2 --json
```

A refusal has `code` and `dispatched` (`false`: nothing sent; `null`: some may
have been). The CLI exits 1 and, with `--json`, prints no next step. Tell the
user what happened in plain words (the screen changed, the switch is off,
macOS needs permission), not the code.

- `desktop_mode_disabled`: the switch is off; only the owner turns it on.
- `desktop_target_changed`: decide again from the fresh frame it carries
  (`observation` in JS), or observe again if it has none.
- `desktop_target_unverified`: malformed action, text too long, point off the
  image or on bare desktop, or no focused window for keys; fix it and observe
  again.
- `desktop_input_failed`, `desktop_worker_failed`: input may be partly sent;
  observe before anything else.
- `target_busy` (or `desktop_busy`): another Computer Use call holds the
  desktop; observe once it ends.
- `invalid_arguments`: send exactly `frame_id` and an `action` object.
- `desktop_drag_unsupported`: ask the user to drag, or use `win.drag` when both
  ends are in one window.
- `desktop_scene_unavailable`: ask the user to check Computer Use and its macOS
  permissions.
- `desktop_audit_unavailable`: Avibe cannot record the input; stop and tell
  the user.
