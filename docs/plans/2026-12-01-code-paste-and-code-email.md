# Getting a verification code in without retyping it

Design study, 2026-12-01 (revised 19:56 and 20:00). Frames only — nothing is implemented, no frame
is approved, and no shape is picked. Max is comparing a resting button he presses against the code
arriving by itself; this is what each one can actually be, on each platform.

## The one thing that is fixed

A page cannot read the clipboard by itself. `navigator.clipboard.readText()` requires transient
user activation in every browser and WebView. There is no page-load read, no "check the clipboard
when the view appears", no polling. This is a platform rule, not an implementation choice, so
anything more automatic than a press has to come from the App's own native layer — which is new
work, and not possible at all in a browser.

What a press then costs is **not** uniform, and this document does not flatten it: a web-drawn
button in a WebView and iOS's own `UIPasteControl` are given different authorization treatment by
the system, and behaviour has changed across OS versions. Neither "it always confirms" nor "it is
always silent" is written here as fact. The rows below say what is *possible*; the confirmation
experience of each needs a device check before anyone promises a number of taps.

## The four shapes

- **A · a resting button** under the field. Press it, the page reads the clipboard, the field fills.
  Pure web, no native work, works on every surface including the website.
- **B · a one-time suggestion** above the field — "粘贴刚才复制的验证码" — shown only when the App has
  noticed a code on the clipboard, gone a few seconds later. Needs the native layer to notice; the
  press still does the reading.
- **C · silent auto-fill**: the field is already filled when the step appears.
- **D · the system's own**: `autocomplete="one-time-code"`, already shipped on the field, plus the
  keyboard's suggestion bar and the platform's code autofill. Costs nothing and is already there.

## What each surface can do

| Surface | A resting button | B notice-then-suggest | C silent auto-fill | D system's own |
| --- | --- | --- | --- | --- |
| macOS App (Tauri) | yes, today | possible — native clipboard read is new work | possible — native only | in place |
| Windows App (Tauri) | yes, today | possible — native clipboard read is new work | possible — native only | in place |
| iPhone App (WKWebView) | yes, today | possible without reading content — see below | **no** | in place |
| avibe.bot website | yes, today | **no** — nothing may look at the clipboard unasked | **no** | in place |

Notes behind the table, with their confidence:

- **No clipboard code exists in the App today.** Verified: the Tauri side has no clipboard plugin
  in `Cargo.toml`, `tauri.conf.json` or any file under `desktop/src-tauri/capabilities/`, and
  `ios/Avibe` contains no `UIPasteboard` use at all. B and C are new capability on every platform,
  not a switch to flip.
- **The bridge to carry it exists.** Verified: the iPhone App already talks to the web UI through
  `window.avibeMobile` (WKWebView script message handlers), and the desktop app has its own state
  channel. So a native-side value could reach the field without new plumbing.
- **iOS can notice without reading.** `UIPasteboard` exposes a change counter and a pattern check
  that reports *whether* something number-shaped is on the pasteboard without handing over the
  content; the content read is what involves the system. That is what makes B reachable on iPhone
  while C is not. Confidence: platform knowledge, not verified on device — a short spike should
  confirm it on the OS versions Avibe supports before this is costed.
- **iOS also has its own paste control**, a system-provided button with its own authorization
  treatment, which is a different path from a web-drawn button. It is a UIKit view, so putting one
  inside a WebView layout means positioning it natively over the page — real work, and worth
  pricing only if B is chosen for iPhone.
- **The App removes WebKit's form accessory bar** (`ios/Avibe/FormAccessoryBar.swift`), so that bar
  is not a place to put anything. Its own comment records that QuickType suggestions — including
  one-time codes — belong to the keyboard and are unaffected. Verified in the repository.

## D first

D is already shipped, costs nothing, and may make the rest unnecessary on iPhone. Apple supports
AutoFill of verification codes from Mail, not only from Messages, so an emailed code can reach the
keyboard's suggestion bar. **Whether it reaches the field inside Avibe's WKWebView has not been
tested**, and that single device check decides how much A/B/C is worth building:

- if the code already appears in the suggestion bar on iPhone, B buys little there;
- if it does not, B is the only shape that gets close to automatic on iPhone.

The code-only email below helps D either way: a message whose body is one code and no other number
is the easiest thing for any such feature to recognise.

## One risk, if C is chosen

The App's sign-in and authenticator steps already submit a code as soon as six digits are present —
`useSignInFlow`'s `onCodeChange` calls `completesCode` and verifies (`src/sign-in/errors.ts:78`),
unless an operation or a cooldown holds the step. Recovery codes wait for the button, and so do a
binding's verification, authenticator setup, and the website.

So a field that fills itself would also submit itself, with whatever six-digit number happened to
be on the clipboard — an order number, a PIN — spending a verification attempt the person never
asked to spend. **Whoever picks C has to decide what happens there**; this round changes no
submission rule, and the `C-silent-desktop` frame keeps a line under the field saying where the
code came from so the number can be checked before it is used. A and B do not have this problem:
the press is the intent.

## Frames

avibe (`ui/design/frames/sign-in/code-paste.design.tsx`, kit `ui/design/kit/sign-in-otp.tsx`):

- `A-button-{phone,desktop}-{zh,en}`, `A-button-phone-ready`, `A-button-phone-small`,
  `A-button-2fa-phone`, `A-button-enroll-desktop` — the resting button
- `B-suggest-{phone,desktop}`, `B-suggest-phone-idle`, `B-suggest-phone-filled`,
  `B-suggest-2fa-phone` — the one-time suggestion, including what the step looks like when nothing
  is detected (which is today, pixel for pixel)
- `C-silent-desktop-{zh,en}` — macOS/Windows only
- `refused-{phone,desktop}-{zh,en}` — the clipboard could not be read: the step names the gesture
  that still works on that device ("长按输入框，选择「粘贴」。" on a phone, "按 ⌘V 或 Ctrl+V 粘贴。"
  in the account window, which runs on Windows too), keeps what was typed, and raises no error.
  A and B both need it.
- `form-inline-phone`, `form-focus-desktop-{idle,active}`, `system-bar-phone` — where a button can
  sit, and the system bar as it is today
- `option-enroll-cells-desktop-{zh,en}` — optional, see below

Today's shipped states are already drawn: `mobile-app/welcome/code-*`, `desktop/sign-in/code`,
`desktop/instances/enroll-*`.

avibe-backend (`design/frames/web-sign-in/code-paste.design.tsx`, kit `design/kit/code-paste.tsx`):

- `login-now-{zh,en}` — today's website code entry
- `login-paste{,-ready,-phone,-refused}-{zh,en}` — A on the website, the only shape it can have
- `reauth-{now,paste}-{zh,en}` — the console's `CodeField`
- `reauth-recovery-{zh,en}` — the 11-character recovery code, deliberately without the action

Scope is the 6-digit account code throughout; the recovery code is left alone.

### Where the code is entered

| Surface | Field | Repository |
| --- | --- | --- |
| App sign-in (macOS, Windows, iPhone) | six cells, `OtpCells` | avibe · `ui/src/sign-in/screens.tsx` |
| App two-step verification (authenticator) | the same six cells | avibe · same file |
| App authenticator setup (desktop account window) | one plain input, unchanged | avibe · `ui/src/desktop/AccountSecondFactorView.tsx` |
| avibe.bot sign-in | one letter-spaced input | avibe-backend · `app/login/login-form.tsx` |
| avibe.bot console re-check and authenticator code | `CodeField`, `kind="totp"` | avibe-backend · `app/_components/two-factor/parts.tsx` |

The iPhone App draws the same React component as macOS and Windows inside its WKWebView — one
field, not a native one.

### Where a button can sit

- **Beside the cells** (`form-inline-phone`): six square cells plus a button do not fit a 375 px
  phone; the cells shrink and crowd the edge.
- **Only while the field has focus** (`form-focus-desktop-*`): the moment it is wanted is before the
  field is touched, and its appearance pushes the column down.
- **Under the field, centred, quiet** — what A draws. B puts its suggestion above the field instead,
  because it arrives and leaves and should not move the field while the person is looking at it.

## The email

Unchanged from the 19:42 revision, and independent of which shape is chosen.

The App's sign-in email becomes the code and nothing else: no button, no link, the code as the body.
A plain line says how to copy it — "电脑上选中验证码后复制；手机上长按验证码并选择复制。" No mail
client allows a working click-to-copy, so no frame draws one. The code is one unbroken selectable
run of digits — letter-spacing, never literal spaces — so one double-click or one long press selects
exactly six digits. The subject line and the preview text carry no code and stay neutral. The
website's email keeps its link.

**Status: a target state. What production delivers today was not read.** The repository's templates
(`supabase/templates/magic_link.html`, `confirmation.html`) branch on `RedirectTo`, and only
`…/auth/callback?source=desktop-app` reaches the code-only branch, which is unstyled and says
"Return to the Avibe desktop app". There is no `ios-app` branch, so rendering those templates with
the iPhone App's marker falls through to the website's email. Separately, the repository's own
records (README / issue, 11-08) say production sends code-only for the `ios-app` marker. The two do
not agree and the hosted templates were not fetched, so what an iPhone receives today is unverified.
Confirm the hosted templates before implementing.

Next to the repository's templates, the proposal covers macOS, Windows and iPhone with one email;
drops the sign-in button, the full link, and the avibe.bot / Docs / GitHub footer links; moves the
code from below a rule to the body; adds the copy line; replaces the unbranded bare HTML and its
"desktop app" wording with the website email's visual language; and keeps the 1-hour expiry.

Dark mode: the frames draw both themes from tokens; the templates pin `color-scheme: light` today,
so a dark rendering needs its own `prefers-color-scheme: dark` block, or it keeps pinning light.

Frames: `mail/sign-in-code/{inbox,body,phone}`, plus the optional `option-subject-code`.

## Optional, not part of anything proposed

1. **The code at the front of the subject line** (`mail/sign-in-code/option-subject-code`). Shows the
   code in the inbox list and on the lock screen without opening the message. The cost: a template's
   subject is one setting for every branch it has, so the website's email would carry a code too,
   and a code in the subject is a code on the lock screen.
2. **The authenticator-setup field as six cells**
   (`sign-in/code-paste/option-enroll-cells-desktop`). Would make every 6-digit code in the App one
   field. Otherwise that page keeps its single input exactly as it ships.

## What has to be settled before building

- Which shape, per surface. The website can only have A.
- The iPhone device check on D, which should come first because it is free and may change the answer.
- If B: whether iPhone uses a web-drawn control or the system's own paste control, each priced
  separately, and a spike confirming the no-content pasteboard check on supported OS versions.
- If C: what happens to the existing submit-on-six rule when the field fills itself.
- The hosted email templates.
