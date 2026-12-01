import { ClipboardPaste, ShieldCheck } from 'lucide-react';
import { QRCodeSVG } from 'qrcode.react';
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import logo from '@/assets/logo.png';
import mailMascot from '@/assets/pet/vibey-message.png';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import type { TranslationKey } from '@/i18n/types';
import { PageMark, Primary, SignInFrame } from '@/sign-in/chrome';
import { SignInChrome, type SignInChromeValue, type SignInFrameProps, useSignInPlatform } from '@/sign-in/chromeContext';
import type { SignInErrorKey } from '@/sign-in/errors';
import { OtpCells } from '@/sign-in/screens';
import { cn } from '@/lib/utils';

import { useDraft } from './draft';

/**
 * Getting the 6-digit code into the field without retyping it (Max, 2026-12-01; at 19:56 he asked
 * to compare a resting button against the code arriving by itself, and has not picked one).
 *
 * These are forms to compare. None is the proposal, and none of them is drawn here as a decision:
 * what each platform can actually do, and what each form would cost to build, is the matrix in
 * `docs/plans/2026-12-01-code-paste-and-code-email.md`. In particular nothing here assumes a new
 * native clipboard bridge, a read on page activation, or a self-drawn "we found a code" prompt —
 * each of those is work the App does not have today, and each is named as such.
 *
 * The one fixed point: a page cannot read the clipboard on its own. `navigator.clipboard.readText()`
 * needs a user gesture in every browser and WebView. That is a platform rule, not an implementation
 * choice. What a gesture then costs differs by platform and by which control is used — a web-drawn
 * button and iOS's own `UIPasteControl` do not get the same authorization treatment — so no frame
 * here promises either "always confirms" or "always silent".
 *
 * Every form leaves the step's own rules alone: the hint, the footer, the primary action, the
 * resend, the 6-digit limit, and when a completed code is submitted all stay exactly as they ship.
 */
export type PasteForm =
  /** Compared: a transient suggestion above the field, which needs the App to notice a code first. */
  | 'suggest'
  /** Compared: a resting button under the field. */
  | 'below'
  /** Compared: a square button on the cells' row, which has to take a cell's width. */
  | 'inline'
  /** Compared: the resting button, drawn only while the field has focus. */
  | 'focus';

const suggestionCopy = (zh: boolean) => (zh ? '粘贴刚才复制的验证码' : 'Paste the code you copied');

/**
 * The suggestion: an offer rather than furniture, here only because the App noticed a code on the
 * clipboard, gone a few seconds later or as soon as the field holds a code. Noticing is the part
 * the App cannot do today — it needs the native layer to say "something code-shaped was copied",
 * which is new work on every platform and impossible in a plain browser.
 */
export function PasteSuggestion({ disabled = false }: { disabled?: boolean }) {
  const draft = useDraft();
  return (
    <div className="mb-4 flex justify-center">
      <Button
        type="button"
        variant="secondary"
        size="sm"
        disabled={disabled}
        className="rounded-full px-5 shadow-elevation-0"
      >
        <ClipboardPaste className="size-4" />
        {draft(suggestionCopy(true), suggestionCopy(false))}
      </Button>
    </div>
  );
}

/** The resting button of the superseded form, for the comparison frames only. */
export function PasteCode({ disabled, compact = false }: { disabled: boolean; compact?: boolean }) {
  const draft = useDraft();
  return (
    <Button
      type="button"
      variant="secondary"
      size={compact ? 'icon' : 'sm'}
      disabled={disabled}
      aria-label={compact ? draft('粘贴验证码', 'Paste code') : undefined}
      className={compact ? 'size-12 shrink-0 rounded-2xl' : 'rounded-full px-5'}
    >
      <ClipboardPaste className="size-4" />
      {compact ? null : draft('粘贴验证码', 'Paste code')}
    </Button>
  );
}

/**
 * What the step says when the environment will not hand over the clipboard: the browser refuses
 * the read, or the person dismissed the system's own Paste confirmation. It names the gesture that
 * still works on this device, and the field keeps whatever was already typed.
 */
export function PasteRefused() {
  const draft = useDraft();
  const desktop = useSignInPlatform() === 'desktop';
  return (
    <p role="status" className="mt-3 text-center text-xs leading-6 text-muted">
      {desktop
        // The account window runs on Windows too (Max, 2026-12-01).
        ? draft('读不到剪贴板。点一下输入框，按 ⌘V 或 Ctrl+V 粘贴。', 'Can’t read the clipboard. Click the field and press ⌘V or Ctrl+V.')
        : draft('读不到剪贴板。长按输入框，选择「粘贴」。', 'Can’t read the clipboard. Press and hold the field, then choose Paste.')}
    </p>
  );
}

/**
 * The line under a field the App filled by itself. A field that fills without being asked has to
 * say who filled it, or the person cannot tell the code apart from one they typed — and cannot
 * tell a wrong clipboard number from a real code before it is spent.
 */
export function SilentFillNotice() {
  const draft = useDraft();
  return (
    <p role="status" className="mt-3 text-center text-xs leading-6 text-muted">
      {draft('已从剪贴板填入，确认无误后继续。', 'Filled from your clipboard — check it, then continue.')}
    </p>
  );
}

/** The field with whatever this platform can offer around it. */
export function OtpWithPaste({
  code,
  label,
  invalid,
  busy,
  form,
  detected = false,
  focused = false,
  refused = false,
  silent = false,
}: {
  code: string;
  label: string;
  invalid: boolean;
  busy: boolean;
  form: PasteForm;
  /** The App noticed a code on the clipboard, so the suggestion is up. */
  detected?: boolean;
  /** For the `focus` comparison: whether the field currently holds focus. */
  focused?: boolean;
  /** The last press could not read the clipboard. */
  refused?: boolean;
  /** The App filled the field on arrival (macOS and Windows only). */
  silent?: boolean;
}) {
  const noop = () => {};
  const cells = (
    <OtpCells code={code} label={label} invalid={invalid} busy={busy} onChange={noop} onFocus={noop} />
  );
  if (form === 'inline') {
    return (
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1">{cells}</div>
        <PasteCode disabled={busy} compact />
      </div>
    );
  }
  return (
    <>
      {form === 'suggest' && detected ? <PasteSuggestion disabled={busy} /> : null}
      {cells}
      {form === 'below' || (form === 'focus' && focused) ? (
        <div className="mt-4 flex justify-center">
          <PasteCode disabled={busy} />
        </div>
      ) : null}
      {refused ? <PasteRefused /> : null}
      {silent ? <SilentFillNotice /> : null}
    </>
  );
}

/**
 * The email-code step. A copy of `CodeEntry` so the shipped component stays untouched; every line
 * is the shipped one, and the only addition is what `OtpWithPaste` puts around the field.
 */
export function CodeEntryDraft({
  email,
  code,
  busy,
  locked,
  errorKey,
  cooldown,
  resent = false,
  form,
  detected,
  focused,
  refused,
  silent,
}: {
  email: string;
  code: string;
  busy: 'verify' | 'resend' | null;
  locked: boolean;
  errorKey: SignInErrorKey | null;
  cooldown: number;
  resent?: boolean;
  form: PasteForm;
  detected?: boolean;
  focused?: boolean;
  refused?: boolean;
  silent?: boolean;
}) {
  const { t } = useTranslation();

  return (
    <SignInFrame back={{ disabled: locked, onBack: () => undefined }}>
      <div className="flex flex-col items-center pt-8 pb-6">
        <img src={mailMascot} alt="" className="mb-5 size-28 object-contain" />
        <h1 className="text-center text-3xl font-semibold leading-tight">{t('mobileApp.code.title')}</h1>
      </div>
      <div className="pb-7 text-center">
        <p className="text-sm leading-7 text-muted">{t('mobileApp.code.sentTo')}</p>
        <p className="break-all text-sm font-medium leading-6">{email}</p>
        <Button
          type="button"
          variant="link"
          size="compact"
          disabled={locked}
          className="mt-1 px-0 text-muted underline"
        >
          {t('mobileApp.code.changeEmail')}
        </Button>
      </div>
      <div className="scroll-mb-4">
        <OtpWithPaste
          code={code}
          label={t('mobileApp.code.label')}
          invalid={errorKey === 'mobileApp.code.invalid'}
          busy={locked}
          form={form}
          detected={detected}
          focused={focused}
          refused={refused}
          silent={silent}
        />
        {/* Kept as it ships: with no resting control, these sentences are the step's own words again. */}
        <p className="mt-5 text-center text-sm leading-6 text-muted">{t('mobileApp.code.hint')}</p>
        <div className="mt-3 min-h-6 text-center text-xs leading-6">
          {errorKey ? (
            <p role="alert" className="text-destructive-ink">{t(errorKey as TranslationKey)}</p>
          ) : resent ? (
            <p role="status" className="text-mint-ink">{t('mobileApp.code.resent')}</p>
          ) : null}
        </div>
        <div className="mt-5" aria-busy={busy === 'verify'}>
          <Primary disabled={locked || code.length !== 6}>
            {busy === 'verify' ? t('mobileApp.code.verifying') : t('mobileApp.code.verify')}
          </Primary>
        </div>
      </div>
      <div className="mt-6 text-center text-sm leading-7">
        <p className="text-muted">{t('mobileApp.code.resendPrompt')}</p>
        <Button
          type="button"
          variant="link"
          size="compact"
          disabled={locked || cooldown > 0}
          className="h-auto max-w-full whitespace-normal px-0 text-sm text-foreground underline"
        >
          {busy === 'resend'
            ? t('mobileApp.code.resending')
            : cooldown > 0
              ? t('mobileApp.code.resendIn', { count: cooldown })
              : t('mobileApp.code.resend')}
        </Button>
      </div>
      <p className="mt-auto pt-7 pb-3 text-center text-xs leading-6 text-muted">
        {t('mobileApp.code.footer')}
      </p>
    </SignInFrame>
  );
}

/** The authenticator step of two-step verification, with the same suggestion. */
export function TotpDraft({
  email,
  code,
  busy,
  locked,
  errorKey,
  form,
  detected,
}: {
  email: string;
  code: string;
  busy: 'verify' | null;
  locked: boolean;
  errorKey: SignInErrorKey | null;
  form: PasteForm;
  detected?: boolean;
}) {
  const { t } = useTranslation();

  return (
    <SignInFrame>
      <div className="flex flex-col items-center pt-8 pb-6">
        <PageMark>
          <ShieldCheck className="size-7 text-mint-ink" />
        </PageMark>
        <h1 className="text-center text-3xl font-semibold leading-tight tracking-tight">
          {t('mobileApp.twoFactor.title')}
        </h1>
      </div>
      <div className="pb-7 text-center">
        <p className="text-sm leading-7 text-muted">{t('mobileApp.twoFactor.onFor')}</p>
        <p className="break-all text-sm font-medium leading-6">{email}</p>
      </div>
      <div>
        <OtpWithPaste
          code={code}
          label={t('mobileApp.twoFactor.totpLabel')}
          invalid={errorKey === 'mobileApp.twoFactor.codeInvalid'}
          busy={locked}
          form={form}
          detected={detected}
        />
        <p className="mt-5 text-center text-sm leading-6 text-muted">{t('mobileApp.twoFactor.totpHint')}</p>
        <div className="mt-3 min-h-6 text-center text-xs leading-6">
          {errorKey ? (
            <p role="alert" className="text-destructive-ink">{t(errorKey as TranslationKey)}</p>
          ) : null}
        </div>
        <div className="mt-5" aria-busy={busy === 'verify'}>
          <Primary disabled={locked || code.length !== 6}>
            {busy === 'verify' ? t('mobileApp.twoFactor.verifying') : t('mobileApp.twoFactor.verify')}
          </Primary>
        </div>
      </div>
      <div className="mt-6 flex flex-col items-center gap-1 text-sm leading-7">
        <Button type="button" variant="link" size="compact" className="h-auto px-0 text-sm text-foreground underline">
          {t('mobileApp.twoFactor.usePasskeyInstead')}
        </Button>
        <Button type="button" variant="link" size="compact" className="h-auto px-0 text-sm text-foreground underline">
          {t('mobileApp.twoFactor.useRecovery')}
        </Button>
      </div>
    </SignInFrame>
  );
}

/**
 * Turning an authenticator on, inside the account window (`src/desktop/AccountSecondFactorView.tsx`).
 * The field stays the shipped single-line input; only the suggestion appears above it. `cells`
 * draws the optional variant that would make this field the same six cells as every other 6-digit
 * code in the App — an extra the owner has not asked for, kept out of the proposal itself.
 */
export function EnrollCodeDraft({
  code,
  busy,
  cells = false,
  detected = false,
}: {
  code: string;
  busy: boolean;
  cells?: boolean;
  detected?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <div className="mx-auto my-auto w-full max-w-md shrink-0 py-6">
      <ShieldCheck className="mx-auto mb-5 size-12 text-mint-ink" />
      <h1 className="text-center text-2xl font-semibold tracking-tight">{t('desktopAccount.enrollFactor')}</h1>
      <p className="mt-3 text-center text-sm leading-6 text-muted">{t('desktopAccount.enrollFactorBody')}</p>
      <div className="mt-6 rounded-3xl border border-edge bg-surface p-6">
        <div className="mb-5 flex flex-wrap items-start gap-5">
          <QRCodeSVG value="otpauth://totp/avibe.bot:max@example.com?secret=JBSWY3DPEHPK3PXP&issuer=avibe.bot" size={160} marginSize={2} />
          <div className="min-w-0 flex-1">
            <p className="text-sm text-muted">{t('desktopAccount.setupKey')}</p>
            <p className="mt-2 break-all font-mono text-sm select-text">JBSWY3DPEHPK3PXP</p>
          </div>
        </div>
        <Label htmlFor="factor-code">{t('desktopAccount.authenticatorCode')}</Label>
        {cells ? (
          <div className="mt-2">
            <OtpWithPaste
              code={code}
              label={t('desktopAccount.authenticatorCode')}
              invalid={false}
              busy={busy}
              form="suggest"
              detected={detected}
            />
          </div>
        ) : (
          <>
            {detected ? <div className="mt-3"><PasteSuggestion disabled={busy} /></div> : null}
            {/* The shipped field, unchanged: one line, any length, `required` on submit. */}
            <Input
              id="factor-code"
              className="mt-2 h-12"
              value={code}
              readOnly
              autoComplete="one-time-code"
              inputMode="numeric"
              disabled={busy}
            />
          </>
        )}
        <Button variant="brand" className="mt-6 w-full rounded-full" disabled={busy || !code.trim()}>
          {t('desktopAccount.finishFactor')}
        </Button>
      </div>
    </div>
  );
}

/**
 * A stand-in for iOS's own keyboard and its suggestion bar, for the comparison frames only: the
 * App does not draw this and this proposal does not change it. The bar is the system's offer to
 * paste a code it recognised — it appears only once the keyboard is open, only when iOS decides
 * to offer it, and it covers the lower part of the step while it is up.
 */
export function SystemKeyboard({ paste }: { paste: boolean }) {
  const draft = useDraft();
  return (
    <div className="border-t border-edge bg-surface-2">
      <div className="flex h-11 items-center justify-center gap-px border-b border-edge px-2 text-sm">
        <span className="flex-1" />
        <span className="h-5 w-px bg-edge" />
        <span className={cn('flex-1 text-center', paste ? 'font-medium text-foreground' : 'text-muted')}>
          {paste ? draft('粘贴 123456', 'Paste 123456') : null}
        </span>
        <span className="h-5 w-px bg-edge" />
        <span className="flex-1" />
      </div>
      <div className="grid grid-cols-3 gap-2 p-3 pb-6">
        {Array.from({ length: 12 }, (_, index) => (
          <span key={index} className="grid h-9 place-items-center rounded-md bg-surface text-sm text-muted shadow-elevation-0">
            {index < 9 ? index + 1 : index === 10 ? 0 : ''}
          </span>
        ))}
      </div>
    </div>
  );
}

/** The App's phone column around a sign-in step, as `MobileOnboarding` draws it. */
function PhoneSignInFrame({ children, back }: SignInFrameProps) {
  const { t } = useTranslation();
  return (
    <main
      className="h-dvh w-full overflow-y-auto bg-bg text-foreground"
      style={{ background: 'var(--gradient-wizard-platforms)' }}
    >
      <div className="mx-auto flex min-h-full w-full max-w-xl shrink-0 flex-col px-6 pt-6 pb-6">
        <header className="flex h-11 shrink-0 items-center justify-between">
          <div className="flex min-w-0 items-center gap-2.5">
            {back ? (
              <Button type="button" variant="ghost" size="icon" disabled={back.disabled} aria-label={t('common.back')}>
                <span className="text-lg">←</span>
              </Button>
            ) : (
              <img src={logo} alt="" className="size-8" />
            )}
            <span className="text-lg font-semibold">{t('mobileApp.brand.name')}</span>
          </div>
        </header>
        {children}
      </div>
    </main>
  );
}

/** The account window's column around a sign-in step, as `DesktopSignIn` draws it. */
function DeskSignInFrame({ children }: SignInFrameProps) {
  return (
    <div className="mx-auto my-auto flex w-full max-w-md shrink-0 flex-col py-4">{children}</div>
  );
}

const PHONE_CHROME: SignInChromeValue = { Frame: PhoneSignInFrame, platform: 'ios' };
const DESK_CHROME: SignInChromeValue = { Frame: DeskSignInFrame, platform: 'desktop' };

/** Draws a step in the App's phone shell, optionally with the system keyboard over its lower part. */
export function OnPhone({ children, keyboard }: { children: ReactNode; keyboard?: ReactNode }) {
  return (
    <div className="relative h-full overflow-hidden">
      <SignInChrome value={PHONE_CHROME}>{children}</SignInChrome>
      {keyboard ? <div className="absolute inset-x-0 bottom-0">{keyboard}</div> : null}
    </div>
  );
}

/** Draws a step in the App's desktop account window. */
export function OnDesktop({ children, pad = true }: { children: ReactNode; pad?: boolean }) {
  return (
    <SignInChrome value={DESK_CHROME}>
      <div className={cn('flex h-full flex-col overflow-y-auto bg-background text-foreground', pad && 'px-10 py-5')}>
        {children}
      </div>
    </SignInChrome>
  );
}
