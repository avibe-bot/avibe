# Paste a verification code, and an email that is only a code

Design proposal, 2026-12-01. Frames only — nothing is implemented, and no frame is approved.

## The problem

Signing in with an emailed code costs a trip to the mailbox and back. Today the product only
*talks* about pasting: the App's code step ends with "可直接粘贴验证码…", the website's code entry
opens with "把邮件里的 6 位验证码粘贴到这里。" Neither offers anything to press. ⌘V works and iOS
will sometimes offer the code in its keyboard bar, but nothing on screen says so, and on a phone
reaching the hidden input by long-press is fiddly.

## The shape of the fix

One action — **粘贴验证码 / Paste code** — directly under the code field, centred, quiet, in every
place a 6-digit code is entered. It fills the field from the clipboard; everything else stays:
`autocomplete="one-time-code"`, the system keyboard's own suggestion, iOS code autofill, ⌘V, the
6-digit limit, the validation, the primary action and every error.

Because the button says what the sentence said, two sentences go away (below).

### Where the code is entered

| Surface | Field | Repository |
| --- | --- | --- |
| App sign-in (macOS, Windows, iPhone) | six cells, `OtpCells` | avibe · `ui/src/sign-in/screens.tsx` |
| App two-step verification | the same six cells | avibe · same file |
| App authenticator setup (desktop account window) | one plain input | avibe · `ui/src/desktop/AccountSecondFactorView.tsx` |
| avibe.bot sign-in | one letter-spaced input | avibe-backend · `app/login/login-form.tsx` |
| avibe.bot console re-check, TOTP, recovery | `CodeField` | avibe-backend · `app/_components/two-factor/parts.tsx` |

The iPhone App draws the same React component as macOS and Windows inside its WKWebView — one
field, not a native one, so the App's three platforms are one design.

### Frames

avibe (`ui/design/frames/sign-in/code-paste.design.tsx`, kit `ui/design/kit/sign-in-otp.tsx`):

- `sign-in/code-paste/paste-phone-{sent,ready,invalid,verifying,small}-{zh,en}` — proposal on iPhone
- `sign-in/code-paste/paste-desktop-{sent,ready}-{zh,en}` — proposal in the account window
- `sign-in/code-paste/paste-2fa-{phone,desktop}-{zh,en}` — two-step verification
- `sign-in/code-paste/paste-enroll-desktop-{zh,en}` — authenticator setup, cells instead of one box
- `sign-in/code-paste/form-inline-phone`, `form-focus-desktop-{idle,active}`, `system-bar-phone` — the
  forms that were compared and not taken

Today's shipped states are already drawn: `mobile-app/welcome/code-*`, `desktop/sign-in/code`,
`desktop/instances/enroll-*`.

avibe-backend (`design/frames/web-sign-in/code-paste.design.tsx`, kit `design/kit/code-paste.tsx`):

- `web-sign-in/code-paste/login-now-{zh,en}` — today's website code entry, for comparison
- `web-sign-in/code-paste/login-paste{,-ready,-phone}-{zh,en}` — proposal
- `web-sign-in/code-paste/reauth-{now,paste}-{zh,en}` — the console's `CodeField`

avibe-backend (`design/frames/mail/sign-in-code.design.tsx`, kit `design/kit/sign-in-code-mail.tsx`):

- `mail/sign-in-code/{inbox,body,phone}` — the App's sign-in email, code only

### Forms compared, and why this one

- **Beside the cells** (`form-inline-phone`): six square cells plus a button do not fit a 375 px
  phone; the cells shrink and crowd the edge.
- **Only while the field has focus** (`form-focus-desktop-*`): the moment the action is wanted is
  before the field is touched, and its appearance pushes the column down.
- **Only the system keyboard's paste bar** (`system-bar-phone`, today): it can only appear after the
  keyboard opens, the system decides whether to offer it at all, and the keyboard covers the lower
  half of the step. It stays, as a shortcut — it cannot be the way in.

## The email

The App's sign-in email becomes the code and nothing else: no button, no link, the code as the body,
and the code at the front of the subject line so a lock-screen notification already shows it. A plain
line says how to copy it — "电脑上选中验证码后复制；手机上长按验证码并选择复制。" No mail client
allows a working click-to-copy, so no frame draws one. The website's email keeps its link: in a
browser the link is the shortest path.

The code is one unbroken selectable run of digits — letter-spacing, never literal spaces — so one
double-click or one long press selects exactly six digits.

Next to what is sent today (`supabase/templates/magic_link.html`, `confirmation.html`, which branch
on `RedirectTo`):

- the code-only branch fires only for `…/auth/callback?source=desktop-app`; the iPhone App gets the
  website's link email. The proposal covers macOS, Windows and iPhone with one email.
- that branch is unbranded bare HTML and says "Return to the Avibe desktop app"; the proposal shares
  the website email's visual language and names no single platform.
- the code moves from below a rule, as the alternative, to the body.
- the sign-in button, the full link, and the avibe.bot / Docs / GitHub footer links all go.
- a copy line is added. The 1-hour expiry is unchanged.

Dark mode: the frames draw both themes from tokens; the template pins `color-scheme: light` today, so
a dark rendering needs its own `prefers-color-scheme: dark` block, or it keeps pinning light.

## What each frame changes or replaces

- Every code step: a 粘贴验证码 button appears directly under the field.
- App email-code step: `mobileApp.code.hint` is deleted — word for word the field's own label above
  it — and `mobileApp.code.footer` drops its paste sentence, keeping only the spam-folder line.
- App two-step verification: `mobileApp.twoFactor.totpHint` moves from below the cells to above
  them, so the button sits directly under the cells on both code steps.
- App authenticator setup: the plain single-line field becomes the same six cells, and its submit
  turns on exactly six digits instead of any non-empty value.
- Website sign-in: `login.otpHint` is deleted; the collapse toggle, verify button, errors and resend
  are untouched.
- Website console: `CodeField` itself is unchanged; the button sits under it, which covers the
  authenticator code and the recovery code at once.
- Nothing changes about autofill, the keyboard's suggestion bar, ⌘V, validation, or submission.

## Open decisions for the owner

1. **Auto-verify after a paste.** A pasted 6-digit code could submit itself, which is what makes a
   paste one press instead of two. It is a behaviour change and is not drawn; say yes and it becomes
   a state in the next round.
2. **The paste permission moment.** On Safari and in the macOS/iOS WebView, reading the clipboard
   raises the system's own Paste confirmation, so the action is press-then-confirm, not one press.
   Chrome asks once per site. It is still shorter than long-press-select-paste, but it is not free.
3. **Website scope.** The website's code entry is folded behind "也可以输入 6 位验证码", and its email
   still carries a working link, so the button earns much less there. Ship it for consistency, or
   leave the website alone.
4. **The website field itself.** It stays one letter-spaced input, deliberately — the six cells are
   the App's. Say so, or align the two.
