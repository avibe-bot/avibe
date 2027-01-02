// Shipped 1Password connection & token-replacement dialog (ui/design: vault/onepassword/connect*, replace*).
// Seals the pasted service account token in the browser as an HPKE blind box bound to a fresh 128-bit
// source id and server-issued challenge approval. The token never enters React state, storage, logs, or
// error payloads; the masked input is cleared on success, token refusal, and dialog close/unmount,
// and kept masked on transient/local errors so the user can retry without creating a new token.
import { useCallback, useEffect, useRef, useState, type ReactNode, type Ref } from 'react';
import { AlertTriangle, CheckCircle2, ExternalLink, FileUp, Link2, Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { useApi } from '@/context/ApiContext';
import {
  base64ToBytes,
  externalSourceConnectBlindBoxContext,
  newExternalSourceId,
  sealExternalSourceConnectBlindBox,
} from '@/lib/vaultCrypto';
import {
  OP_SERVICE_ACCOUNT_CREATE_URL,
  OP_SERVICE_ACCOUNT_DIRECTORY_URL,
  displayVaultTitles,
  extractOnePasswordError,
  isTokenRefusedCode,
  onePasswordConnectErrorMessage,
} from '@/lib/vaultOnePassword';

import { AvaultAuthorizationNotice } from './avault-authorization-notice';
import { Button } from './button';
import { Dialog, DialogContent, DialogTitle } from './dialog';
import { InfoHint } from './info-hint';
import { Input } from './input';
import { SegmentedRadio } from './segmented';

export type VaultImportSource = 'env' | 'onepassword';

export function VaultOnePasswordSourceChoice({
  value,
  onChange,
  disabled = false,
  autoFocusSelected = false,
}: {
  value: VaultImportSource;
  onChange: (next: VaultImportSource) => void;
  disabled?: boolean;
  autoFocusSelected?: boolean;
}) {
  const { t } = useTranslation();
  const containerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!autoFocusSelected) return;
    const selectedBtn = containerRef.current?.querySelector<HTMLButtonElement>('[role="radio"][aria-checked="true"]');
    selectedBtn?.focus();
  }, [autoFocusSelected, value]);

  return (
    <div ref={containerRef}>
      <SegmentedRadio<VaultImportSource>
        value={value}
        onChange={(next) => {
          if (!disabled) onChange(next);
        }}
        ariaLabel={t('vaults.onepassword.sourceLabel')}
        options={[
          { id: 'env', label: t('vaults.onepassword.sourceEnv'), icon: FileUp, disabled },
          { id: 'onepassword', label: t('vaults.onepassword.sourceOnePassword'), icon: Link2, disabled },
        ]}
      />
    </div>
  );
}

export type OnePasswordVaultCount = {
  id: string;
  name: string;
  count: number;
  state?: 'active' | 'gone' | 'too_large';
};

export type VaultOnePasswordConnectContentProps = {
  phase: 'paste' | 'connected';
  /** True when replacing an existing token via 「换令牌」; hides the source choice and changes title/intro/reminder. */
  replace?: boolean;
  /** Optional `.env file | 1Password` choice shown at the top of the connect step. */
  sourceChoice?: ReactNode;
  vaults?: OnePasswordVaultCount[];
  tokenInputRef?: Ref<HTMLInputElement>;
  hasToken?: boolean;
  /** Static bullet placeholder used only by the `connect-refused` design frame (never holds a real token). */
  displayDots?: boolean;
  /** When true without an explicit `error` string, displays the localized `tokenRefused` line. */
  tokenRefused?: boolean;
  onTokenInput?: (hasValue: boolean) => void;
  submitting?: boolean;
  error?: string | null;
  avaultAuthorizationNotice?: ReactNode;
  onCancel?: () => void;
  onSubmit?: () => void;
  onDone?: () => void;
};

export type VaultOnePasswordConnectViewProps = VaultOnePasswordConnectContentProps & {
  open: boolean;
  onOpenChange: (open: boolean) => void;
};

function Step({ n, children }: { n: number; children: ReactNode }) {
  return (
    <li className="flex items-start gap-2.5">
      <span className="mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-full border border-border-strong text-2xs font-semibold text-muted">
        {n}
      </span>
      <div className="flex min-w-0 flex-1 flex-col gap-2 text-sm leading-relaxed text-foreground">{children}</div>
    </li>
  );
}

/**
 * Dialog-inner content (header + body) shared by standalone `VaultOnePasswordConnectView`
 * and `VaultEnvImportDialog` (which keeps ONE `<Dialog>` mounted across `.env | 1Password`).
 */
export function VaultOnePasswordConnectContent({
  phase,
  replace = false,
  sourceChoice,
  vaults = [],
  tokenInputRef,
  hasToken = false,
  displayDots = false,
  tokenRefused = false,
  onTokenInput,
  submitting = false,
  error = null,
  avaultAuthorizationNotice,
  onCancel,
  onSubmit,
  onDone,
}: VaultOnePasswordConnectContentProps) {
  const { t } = useTranslation();
  const title = replace ? t('vaults.onepassword.replaceTitle') : t('vaults.onepassword.connectTitle');
  const displayError = error ?? (tokenRefused ? t('vaults.onepassword.tokenRefused') : null);

  return (
    <>
      <DialogTitle className="sr-only">{title}</DialogTitle>
      <div className="flex min-w-0 items-center gap-3 pr-6">
        <span className="flex size-10 shrink-0 items-center justify-center rounded-xl bg-accent/15 text-accent-ink">
          <Link2 className="size-5" />
        </span>
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className="break-words text-sm font-semibold text-foreground">{title}</span>
        </div>
      </div>

      {phase === 'connected' ? (
        <div className="flex min-w-0 flex-col gap-4">
          <div role="status" className="flex items-center gap-2 text-sm font-medium text-foreground">
            <CheckCircle2 className="size-4 shrink-0 text-mint-ink" />
            {t('vaults.onepassword.connectedStatus')}
          </div>
          <ul className="flex flex-col gap-2">
            {vaults.map((vault) => (
              <li
                key={vault.id}
                className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-xl border border-edge bg-surface-2 px-3.5 py-3 shadow-elevation-0"
              >
                <Link2 className="size-4 shrink-0 text-accent-ink" />
                <span className="min-w-0 flex-1 truncate text-sm font-semibold text-foreground">{vault.name}</span>
                <span className="text-xs tabular-nums text-muted">
                  {vault.state === 'too_large'
                    ? t('vaults.onepassword.errors.list_too_large')
                    : t('vaults.onepassword.vaultEntries', { count: vault.count })}
                </span>
              </li>
            ))}
          </ul>
          {replace ? (
            <p className="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm leading-relaxed text-foreground">
              <span>{t('vaults.onepassword.oldAccountReminder')}</span>
              <a
                href={OP_SERVICE_ACCOUNT_DIRECTORY_URL}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1 text-xs font-medium text-accent-ink underline-offset-2 hover:underline"
              >
                {t('vaults.onepassword.openPage')}
                <ExternalLink className="size-3" />
              </a>
            </p>
          ) : null}
          <div className="flex items-center justify-end gap-2 border-t border-border pt-3">
            <Button type="button" onClick={onDone ?? onCancel}>
              {t('vaults.onepassword.done')}
            </Button>
          </div>
        </div>
      ) : (
        <div className="flex min-w-0 flex-col gap-4">
          {replace ? (
            <p className="text-sm leading-relaxed text-foreground">
              {t('vaults.onepassword.replaceIntro')}
            </p>
          ) : (
            <>
              {sourceChoice}
              <div className="flex items-start gap-1.5 text-sm leading-relaxed text-foreground">
                <span className="min-w-0">{t('vaults.onepassword.syncIntro')}</span>
                <InfoHint
                  className="mt-0.5"
                  label={t('vaults.onepassword.syncIntroHintLabel')}
                  content={t('vaults.onepassword.syncIntroHint')}
                />
              </div>
            </>
          )}

          {avaultAuthorizationNotice}

          <ol className="flex flex-col gap-4">
            <Step n={1}>
              <span>{t('vaults.onepassword.step1')}</span>
              <span className="flex items-center gap-1.5 text-xs">
                <a
                  href={OP_SERVICE_ACCOUNT_CREATE_URL}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-1 font-medium text-accent-ink underline-offset-2 hover:underline"
                >
                  {t('vaults.onepassword.openPage')}
                  <ExternalLink className="size-3" />
                </a>
                <InfoHint
                  label={t('vaults.onepassword.step1HintLabel')}
                  content={t('vaults.onepassword.step1Hint')}
                />
              </span>
            </Step>
            <Step n={2}>
              <span>{t('vaults.onepassword.step2')}</span>
              <Input
                ref={tokenInputRef}
                type={displayDots ? 'text' : 'password'}
                readOnly={displayDots || submitting}
                value={displayDots ? '•'.repeat(36) : undefined}
                onChange={
                  displayDots
                    ? undefined
                    : (event) => onTokenInput?.(event.target.value.trim().length > 0)
                }
                onKeyDown={
                  displayDots
                    ? undefined
                    : (event) => {
                        if (event.key === 'Enter' && hasToken && !submitting) {
                          event.preventDefault();
                          onSubmit?.();
                        }
                      }
                }
                name="op-service-account-token"
                autoComplete="off"
                autoCorrect="off"
                autoCapitalize="off"
                spellCheck={false}
                data-1p-ignore="true"
                data-lpignore="true"
                data-bwignore="true"
                data-form-type="other"
                aria-label={t('vaults.onepassword.tokenLabel')}
                placeholder={t('vaults.onepassword.tokenPlaceholder')}
                className="font-mono"
                aria-invalid={Boolean(displayError) || undefined}
              />
              {displayError ? (
                <span role="alert" className="flex items-start gap-1.5 text-xs leading-relaxed text-destructive-ink">
                  <AlertTriangle className="mt-0.5 size-3.5 shrink-0" />
                  {displayError}
                </span>
              ) : null}
            </Step>
          </ol>

          <div className="flex items-center justify-end gap-2 border-t border-border pt-3">
            <Button
              type="button"
              variant="ghost"
              disabled={submitting}
              onClick={onCancel}
            >
              {t('vaults.dialog.cancel')}
            </Button>
            <Button
              type="button"
              disabled={submitting || !hasToken}
              onClick={onSubmit}
            >
              {submitting ? (
                <>
                  <Loader2 className="size-4 animate-spin" />
                  {t('vaults.onepassword.connecting')}
                </>
              ) : (
                t('vaults.onepassword.connectAction')
              )}
            </Button>
          </div>
        </div>
      )}
    </>
  );
}

/** Pure props-only dialog view shared by standalone replace and `ui/design: vault/onepassword/{connect*,replace*}`. */
export function VaultOnePasswordConnectView({
  open,
  onOpenChange,
  onCancel,
  onDone,
  ...contentProps
}: VaultOnePasswordConnectViewProps) {
  const { t } = useTranslation();
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent keepOnOutsideClick className="max-w-xl" closeLabel={t('common.close')}>
        <VaultOnePasswordConnectContent
          {...contentProps}
          onCancel={onCancel ?? (() => onOpenChange(false))}
          onDone={onDone ?? (() => onOpenChange(false))}
        />
      </DialogContent>
    </Dialog>
  );
}

/** Stateful body without `<Dialog>` wrapper, used inside `VaultEnvImportDialog` and `VaultOnePasswordConnectDialog`. */
export function VaultOnePasswordConnectPanel({
  open = true,
  replaceSourceId,
  sourceChoice,
  onSubmittingChange,
  onClose,
  onConnected,
}: {
  open?: boolean;
  replaceSourceId?: string | null;
  sourceChoice?: ReactNode;
  onSubmittingChange?: (submitting: boolean) => void;
  onClose: () => void;
  onConnected: () => void;
}) {
  const { t } = useTranslation();
  const api = useApi();
  const tokenInputElRef = useRef<HTMLInputElement | null>(null);
  const mountedRef = useRef(true);

  const tokenInputRef = useCallback((node: HTMLInputElement | null) => {
    if (!node && tokenInputElRef.current) {
      tokenInputElRef.current.value = '';
    }
    tokenInputElRef.current = node;
  }, []);

  const [phase, setPhase] = useState<'paste' | 'connected'>('paste');
  const [hasToken, setHasToken] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [needsAvaultAuth, setNeedsAvaultAuth] = useState(false);
  const [vaults, setVaults] = useState<OnePasswordVaultCount[]>([]);

  const clearTokenInput = useCallback(() => {
    if (tokenInputElRef.current) {
      tokenInputElRef.current.value = '';
    }
    setHasToken(false);
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      onSubmittingChange?.(false);
    };
  }, [onSubmittingChange]);

  // Empty the uncontrolled token DOM input immediately whenever the dialog closes,
  // without flipping the dialog content back to `.env` during the exit fade.
  useEffect(() => {
    if (!open && tokenInputElRef.current) {
      tokenInputElRef.current.value = '';
    }
  }, [open]);

  const handleClose = useCallback(() => {
    if (submitting) return;
    clearTokenInput();
    onClose();
  }, [clearTokenInput, onClose, submitting]);

  const handleSubmit = useCallback(async () => {
    const rawToken = tokenInputElRef.current?.value.trim() ?? '';
    if (!rawToken || submitting) return;

    setSubmitting(true);
    onSubmittingChange?.(true);
    setError(null);
    setNeedsAvaultAuth(false);
    let shouldClearToken = false;
    try {
      const sourceId = newExternalSourceId();
      const replacePayload = replaceSourceId ? { replace_source_id: replaceSourceId } : {};

      const challenge = await api.createVaultSourceChallenge({
        source_id: sourceId,
        ...replacePayload,
      });
      if (!challenge?.ok) {
        if (isTokenRefusedCode(challenge?.code)) shouldClearToken = true;
        if (challenge?.code === 'avault_authorization_required') {
          if (mountedRef.current) setNeedsAvaultAuth(true);
          return;
        }
        if (mountedRef.current) setError(onePasswordConnectErrorMessage(t, challenge));
        return;
      }
      if (
        typeof challenge.public_key !== 'string' ||
        typeof challenge.fingerprint !== 'string' ||
        typeof challenge.nonce !== 'string' ||
        typeof challenge.expires_at_unix !== 'number'
      ) {
        if (mountedRef.current) setError(t('vaults.onepassword.connectFailed'));
        return;
      }

      // Bind the blind box to the home's own nonce and expiry (never the browser's clock)
      // and verify the pinned avault public key fingerprint before sealing.
      const context = externalSourceConnectBlindBoxContext(
        sourceId,
        {
          nonce: base64ToBytes(challenge.nonce),
          expiresAtUnix: challenge.expires_at_unix,
        },
        'onepassword',
      );
      const blindBox = await sealExternalSourceConnectBlindBox(
        rawToken,
        { public_key: challenge.public_key, fingerprint: challenge.fingerprint },
        context,
      );

      const res = await api.connectVaultSource({
        source_id: sourceId,
        ...replacePayload,
        blind_box: blindBox,
        approval: {
          nonce: challenge.nonce,
          expires_at_unix: challenge.expires_at_unix,
        },
      });
      if (!res?.ok) {
        if (isTokenRefusedCode(res?.code)) shouldClearToken = true;
        if (!mountedRef.current) return;
        if (res?.code === 'avault_authorization_required') {
          setNeedsAvaultAuth(true);
          return;
        }
        setError(onePasswordConnectErrorMessage(t, res));
        return;
      }

      shouldClearToken = true;
      if (!mountedRef.current) return;
      const connectedSource = res.source;
      const labels = connectedSource ? displayVaultTitles([connectedSource]) : new Map<string, string>();
      const nextVaults = (connectedSource?.vaults ?? []).map((v) => ({
        id: v.id,
        name: labels.get(`${connectedSource!.source_id}:${v.id}`) ?? v.title,
        count: v.active_items,
        state: v.state,
      }));
      setVaults(nextVaults);
      setPhase('connected');
      onConnected();
    } catch (err: unknown) {
      const parsed = extractOnePasswordError(err);
      if (isTokenRefusedCode(parsed.code)) shouldClearToken = true;
      if (!mountedRef.current) return;
      if (parsed.code === 'avault_authorization_required') {
        setNeedsAvaultAuth(true);
        return;
      }
      setError(onePasswordConnectErrorMessage(t, parsed));
    } finally {
      // Clear the token on success or token refusal (and on dialog close/unmount); keep it masked
      // on transient/local errors so the user does not have to create a new 1Password service account.
      if (shouldClearToken) clearTokenInput();
      onSubmittingChange?.(false);
      if (mountedRef.current) setSubmitting(false);
    }
  }, [api, clearTokenInput, onConnected, onSubmittingChange, replaceSourceId, submitting, t]);

  return (
    <VaultOnePasswordConnectContent
      phase={phase}
      replace={Boolean(replaceSourceId)}
      sourceChoice={sourceChoice}
      vaults={vaults}
      tokenInputRef={tokenInputRef}
      hasToken={hasToken}
      onTokenInput={(hasValue) => {
        setHasToken(hasValue);
        if (error) setError(null);
      }}
      submitting={submitting}
      error={error}
      avaultAuthorizationNotice={
        needsAvaultAuth ? <AvaultAuthorizationNotice forceVisible /> : undefined
      }
      onCancel={handleClose}
      onSubmit={() => {
        void handleSubmit();
      }}
      onDone={handleClose}
    />
  );
}

/** Standalone dialog wrapper for 「换令牌」 (`replaceSourceId`) and direct callers. */
export function VaultOnePasswordConnectDialog({
  open,
  onOpenChange,
  replaceSourceId,
  sourceChoice,
  onSubmittingChange,
  onConnected,
  onCloseAutoFocus,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** When set, replaces this existing connected source (`换令牌`). */
  replaceSourceId?: string | null;
  sourceChoice?: ReactNode;
  onSubmittingChange?: (submitting: boolean) => void;
  onConnected: () => void;
  onCloseAutoFocus?: (event: Event) => void;
}) {
  const { t } = useTranslation();
  const [submitting, setSubmitting] = useState(false);

  const handleSubmittingChange = useCallback(
    (next: boolean) => {
      setSubmitting(next);
      onSubmittingChange?.(next);
    },
    [onSubmittingChange],
  );

  const handleOpenChange = useCallback(
    (next: boolean) => {
      if (!next && submitting) return;
      onOpenChange(next);
    },
    [onOpenChange, submitting],
  );

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent
        keepOnOutsideClick
        className="max-w-xl"
        closeLabel={t('common.close')}
        onCloseAutoFocus={onCloseAutoFocus}
      >
        <VaultOnePasswordConnectPanel
          open={open}
          replaceSourceId={replaceSourceId}
          sourceChoice={sourceChoice}
          onSubmittingChange={handleSubmittingChange}
          onClose={() => handleOpenChange(false)}
          onConnected={onConnected}
        />
      </DialogContent>
    </Dialog>
  );
}
