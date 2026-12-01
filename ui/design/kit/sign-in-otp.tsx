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
 * A proposed paste action for the shared 6-digit code field (`src/sign-in/screens.tsx` `OtpCells`),
 * which the App draws on macOS, Windows and iOS alike. The cells, the mail mascot, the headings and
 * every unchanged sentence here are the shipped ones; only the paste row and the deletions marked
 * below are the proposal. avibe.bot's web sign-in is a different repository and a different field
 * (one letter-spaced input) — it is out of this proposal's scope.
 */
export type PasteForm =
  /** Recommended: one quiet pill centred under the cells. */
  | 'below'
  /** Compared: a square button on the cells' row, which has to take a cell's width. */
  | 'inline'
  /** Compared: the same pill, drawn only while the field has focus. */
  | 'focus';

/** The new control itself. Disabled with the rest of the step while an operation runs. */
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
 * What the step says when the environment will not hand over the clipboard: a browser that refuses
 * the read, a WebView without the permission, or a person who dismissed the system's own Paste
 * confirmation. It names the gesture that still works on this device, and the field keeps whatever
 * was already typed.
 */
export function PasteRefused() {
  const draft = useDraft();
  const desktop = useSignInPlatform() === 'desktop';
  return (
    <p role="status" className="mt-3 text-center text-xs leading-6 text-muted">
      {desktop
        ? draft('读不到剪贴板。点一下输入框，按 ⌘V 或 Ctrl+V 粘贴。', 'Can’t read the clipboard. Click the field and press ⌘V or Ctrl+V.')
        : draft('读不到剪贴板。长按输入框，选择「粘贴」。', 'Can’t read the clipboard. Press and hold the field, then choose Paste.')}
    </p>
  );
}

/** The cells with the paste action in the placement a frame is comparing. */
export function OtpWithPaste({
  code,
  label,
  invalid,
  busy,
  form,
  focused = false,
  refused = false,
}: {
  code: string;
  label: string;
  invalid: boolean;
  busy: boolean;
  form: PasteForm;
  /** For the `focus` comparison: whether the field currently holds focus. */
  focused?: boolean;
  /** The last press could not read the clipboard. */
  refused?: boolean;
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
      {cells}
      {form === 'below' || focused ? (
        <div className="mt-4 flex justify-center">
          <PasteCode disabled={busy} />
        </div>
      ) : null}
      {refused ? <PasteRefused /> : null}
    </>
  );
}

/**
 * The email-code step with the paste action. A copy of `CodeEntry` so the shipped component stays
 * untouched; everything but the paste row and the two deletions is the shipped markup.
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
  focused,
  refused,
}: {
  email: string;
  code: string;
  busy: 'verify' | 'resend' | null;
  locked: boolean;
  errorKey: SignInErrorKey | null;
  cooldown: number;
  resent?: boolean;
  form: PasteForm;
  focused?: boolean;
  refused?: boolean;
}) {
  const { t } = useTranslation();
  const draft = useDraft();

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
          focused={focused}
          refused={refused}
        />
        {/* Deleted: `mobileApp.code.hint`, word for word the field's own label above it. */}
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
      {/* Replaced: the footer no longer has to teach pasting, so only the spam line stays. */}
      <p className="mt-auto pt-7 pb-3 text-center text-xs leading-6 text-muted">
        {draft('没看到邮件？检查一下垃圾邮件文件夹。', 'No email? Check your spam folder.')}
      </p>
    </SignInFrame>
  );
}

/** The authenticator step of two-step verification, with the same paste action. */
export function TotpDraft({
  email,
  code,
  busy,
  locked,
  errorKey,
  form,
}: {
  email: string;
  code: string;
  busy: 'verify' | null;
  locked: boolean;
  errorKey: SignInErrorKey | null;
  form: PasteForm;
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
        <OtpCells
          code={code}
          label={t('mobileApp.twoFactor.totpLabel')}
          invalid={errorKey === 'mobileApp.twoFactor.codeInvalid'}
          busy={locked}
          onChange={() => undefined}
          onFocus={() => undefined}
        />
        {/* Kept where it ships: this hint says where the code comes from, and it is not the
            field's own label repeated. The action follows it. */}
        <p className="mt-5 text-center text-sm leading-6 text-muted">{t('mobileApp.twoFactor.totpHint')}</p>
        {form === 'below' ? (
          <div className="mt-4 flex justify-center">
            <PasteCode disabled={locked} />
          </div>
        ) : null}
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
 * The field stays the shipped single-line input; only the paste action is added under it. `cells`
 * draws the optional variant that would make this field the same six cells as every other 6-digit
 * code in the App — an extra the owner has not asked for, kept out of the proposal itself.
 */
export function EnrollCodeDraft({ code, busy, cells = false }: { code: string; busy: boolean; cells?: boolean }) {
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
              form="below"
            />
          </div>
        ) : (
          <>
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
            <div className="mt-3 flex justify-center">
              <PasteCode disabled={busy} />
            </div>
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
 * to offer it, and it covers the step's own Verify button while it is up.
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
