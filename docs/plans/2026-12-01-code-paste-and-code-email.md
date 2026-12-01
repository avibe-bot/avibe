# Paste a verification code, and an email that is only a code

Design proposal, 2026-12-01, revised after cross-check. Frames only — nothing is implemented, and
no frame is approved.

## The problem

Signing in with an emailed code costs a trip to the mailbox and back. Today the product only
*talks* about pasting: the App's code step ends with "可直接粘贴验证码…", the website's code entry
opens with "把邮件里的 6 位验证码粘贴到这里。" Neither offers anything to press. ⌘V works and iOS
will sometimes offer the code in its keyboard bar, but nothing on screen says so, and on a phone
reaching the hidden input by long-press is fiddly.

## The proposal

One action — **粘贴验证码 / Paste code** — directly under the code field, centred, quiet, always
there rather than appearing on focus, in every place a 6-digit code is entered. It fills the field
from the clipboard. Everything else stays: `autocomplete="one-time-code"`, the system keyboard's
own suggestion, iOS code autofill, ⌘V, the 6-digit limit, the validation, the primary action and
every error.

**It adds no new submission behaviour.** A paste runs the field's own `onChange`, so where a caller
already verifies a completed code by itself — `useSignInFlow`, for the email code and the
authenticator code, unless an operation or a cooldown holds the step — a paste goes straight to
verifying, exactly as typing the sixth digit does today. Where the caller waits for its button — a
binding's verification, authenticator setup, the website — it keeps waiting.

**Scope is the 6-digit account code.** The recovery code (11 characters of free text) does not get
the action; `web-sign-in/code-paste/reauth-recovery` draws it without one.

### Where the code is entered

| Surface | Field | Repository |
| --- | --- | --- |
| App sign-in (macOS, Windows, iPhone) | six cells, `OtpCells` | avibe · `ui/src/sign-in/screens.tsx` |
| App two-step verification (authenticator) | the same six cells | avibe · same file |
| App authenticator setup (desktop account window) | one plain input, unchanged | avibe · `ui/src/desktop/AccountSecondFactorView.tsx` |
| avibe.bot sign-in | one letter-spaced input | avibe-backend · `app/login/login-form.tsx` |
| avibe.bot console re-check and authenticator code | `CodeField`, `kind="totp"` | avibe-backend · `app/_components/two-factor/parts.tsx` |

The iPhone App draws the same React component as macOS and Windows inside its WKWebView — one
field, not a native one, so the App's three platforms are one design.

### Frames

avibe (`ui/design/frames/sign-in/code-paste.design.tsx`, kit `ui/design/kit/sign-in-otp.tsx`):

- `paste-phone-{sent,ready,invalid,verifying,small}-{zh,en}` — proposal on iPhone
- `paste-desktop-{sent,ready}-{zh,en}` — proposal in the account window
- `paste-2fa-{phone,desktop}-{zh,en}` — two-step verification
- `paste-enroll-desktop-{zh,en}` — authenticator setup: the shipped single field, button added
- `paste-{phone,desktop}-refused-{zh,en}` — the clipboard could not be read
- `form-inline-phone`, `form-focus-desktop-{idle,active}`, `system-bar-phone` — forms compared, not taken
- `option-enroll-cells-desktop-{zh,en}` — **optional**, see below

Today's shipped states are already drawn: `mobile-app/welcome/code-*`, `desktop/sign-in/code`,
`desktop/instances/enroll-*`.

avibe-backend (`design/frames/web-sign-in/code-paste.design.tsx`, kit `design/kit/code-paste.tsx`):

- `login-now-{zh,en}` — today's website code entry, for comparison
- `login-paste{,-ready,-phone,-refused}-{zh,en}` — proposal
- `reauth-{now,paste}-{zh,en}` — the console's `CodeField`
- `reauth-recovery-{zh,en}` — the recovery code, deliberately without the action

avibe-backend (`design/frames/mail/sign-in-code.design.tsx`, kit `design/kit/sign-in-code-mail.tsx`):

- `{inbox,body,phone}` — the App's sign-in email, code only
- `option-subject-code` — **optional**, see below

### Forms compared, and why this one

- **Beside the cells** (`form-inline-phone`): six square cells plus a button do not fit a 375 px
  phone; the cells shrink and crowd the edge.
- **Only while the field has focus** (`form-focus-desktop-*`): the moment the action is wanted is
  before the field is touched, and its appearance pushes the column down.
- **Only the system keyboard's paste bar** (`system-bar-phone`, today): it can only appear after the
  keyboard opens, the system decides whether to offer it at all, and the keyboard covers the lower
  half of the step. It stays, as a shortcut — it cannot be the way in.

### When the clipboard cannot be read

A browser may refuse the read, a WebView may lack the permission, and on Safari the person may
dismiss the system's own Paste confirmation. The step then says what still works on that device —
"读不到剪贴板。长按输入框，选择「粘贴」。" on a phone, "…点一下输入框，按 ⌘V 粘贴。" on a
computer — keeps whatever was typed, and raises no error.

## The email

The App's sign-in email becomes the code and nothing else: no button, no link, the code as the body.
A plain line says how to copy it — "电脑上选中验证码后复制；手机上长按验证码并选择复制。" No mail
client allows a working click-to-copy, so no frame draws one. The code is one unbroken selectable
run of digits — letter-spacing, never literal spaces — so one double-click or one long press selects
exactly six digits. The subject line and the preview text carry no code and stay neutral. The
website's email keeps its link: in a browser the link is the shortest path.

**Status: a target state. What production delivers today was not read.** The repository's templates
(`supabase/templates/magic_link.html`, `confirmation.html`) branch on `RedirectTo`, and only
`…/auth/callback?source=desktop-app` reaches the code-only branch, which is unstyled and says
"Return to the Avibe desktop app". There is no `ios-app` branch, so rendering those templates with
the iPhone App's marker falls through to the website's email. Separately, the repository's own
records (README / issue, 11-08) say production sends code-only for the `ios-app` marker. The two do
not agree and the hosted templates were not fetched, so what an iPhone receives today is unverified.
Confirm the hosted templates before implementing.

Next to the repository's templates, the proposal:

- covers macOS, Windows and iPhone with one email instead of one marker;
- drops the sign-in button, the full link, and the avibe.bot / Docs / GitHub footer links;
- moves the code from below a rule, as the alternative, to the body;
- adds the copy line;
- replaces the unbranded bare HTML and its "desktop app" wording with the website email's visual
  language and no platform name;
- keeps the 1-hour expiry.

Dark mode: the frames draw both themes from tokens; the templates pin `color-scheme: light` today,
so a dark rendering needs its own `prefers-color-scheme: dark` block, or it keeps pinning light.

## Optional, not part of the proposal

Two extras go beyond what was asked. They are drawn so the owner can pick them, and are not
included by default.

1. **The code at the front of the subject line** (`mail/sign-in-code/option-subject-code`). It would
   show the code in the inbox list and in a lock-screen notification, with no need to open the
   message. The cost: a template's subject is one setting for every branch it has, so the website's
   email would carry a code in its subject too, and a code in the subject is a code on the lock
   screen.
2. **The authenticator-setup field as six cells**
   (`sign-in/code-paste/option-enroll-cells-desktop`). It would make every 6-digit code in the App
   one field. The proposal itself leaves that page's single input exactly as it ships and only adds
   the button.

## What is left to confirm

- On Safari and in the macOS/iOS WebView, reading the clipboard raises the system's own Paste
  confirmation, so the action is press-then-confirm, not one press. Chrome asks once per site. It is
  still shorter than long-press-select-paste, but it is not free.
- The website keeps one letter-spaced input and the six cells stay the App's. That difference is
  deliberate in this proposal; say so, or align the two in a later round.
- The hosted email templates, as above.
