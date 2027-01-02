// Shipped 1Password connection & token-replacement dialog (ui/design: vault/onepassword/connect*, replace*).
// Seals the pasted service account token in the browser as an HPKE blind box bound to a fresh 128-bit
// source id and server-issued challenge approval. The token never enters React state, storage, logs, or
// error payloads, and the masked input is cleared immediately when the request returns or the dialog closes.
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
  onePasswordErrorMessage,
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
}: {
  value: VaultImportSource;
  onChange: (next: VaultImportSource) => void;
  disabled?: boolean;
}) {
  const { t } = useTranslation();
  return (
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
  );
}

export type OnePasswordVaultCount = {
  name: string;
  count: number;
};

export type VaultOnePasswordConnectViewProps = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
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
  onSubmit?: () => void;
  onDone?: () => void;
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

/** Pure props-only view shared by the shipped dialog and `ui/design: vault/onepassword/{connect*,replace*}`. */
export function VaultOnePasswordConnectView({
  open,
  onOpenChange,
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
  onSubmit,
  onDone,
}: VaultOnePasswordConnectViewProps) {
  const { t } = useTranslation();
  const title = replace ? t('vaults.onepassword.replaceTitle') : t('vaults.onepassword.connectTitle');
  const displayError = error ?? (tokenRefused ? t('vaults.onepassword.tokenRefused') : null);

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent keepOnOutsideClick className="max-w-xl" closeLabel={t('common.close')}>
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
                  key={vault.name}
                  className="flex items-center gap-3 rounded-xl border border-edge bg-surface-2 px-3.5 py-3 shadow-elevation-0"
                >
                  <Link2 className="size-4 shrink-0 text-accent-ink" />
                  <span className="min-w-0 flex-1 truncate text-sm font-semibold text-foreground">{vault.name}</span>
                  <span className="text-xs tabular-nums text-muted">
                    {t('vaults.onepassword.vaultEntries', { count: vault.count })}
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
              <Button type="button" onClick={onDone ?? (() => onOpenChange(false))}>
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
                onClick={() => onOpenChange(false)}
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
      </DialogContent>
    </Dialog>
  );
}

function extractApiError(err: unknown): { code?: string; message?: string; retry_after_secs?: number } {
  if (typeof err !== 'object' || err === null) return {};
  const payload = 'payload' in err && typeof err.payload === 'object' && err.payload !== null
    ? (err.payload as Record<string, unknown>)
    : (err as Record<string, unknown>);
  const code = typeof payload.code === 'string'
    ? payload.code
    : 'code' in err && typeof (err as { code?: unknown }).code === 'string'
      ? (err as { code: string }).code
      : undefined;
  const message = typeof payload.message === 'string'
    ? payload.message
    : err instanceof Error
      ? err.message
      : undefined;
  const retry = typeof payload.retry_after_secs === 'number' ? payload.retry_after_secs : undefined;
  return { code, message, retry_after_secs: retry };
}

/** Stateful container wiring challenge -> client-side HPKE blind-box sealing -> connect/replace. */
export function VaultOnePasswordConnectDialog({
  open,
  onOpenChange,
  replaceSourceId,
  sourceChoice,
  onSubmittingChange,
  onConnected,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** When set, replaces this existing connected source (`换令牌`). */
  replaceSourceId?: string | null;
  sourceChoice?: ReactNode;
  onSubmittingChange?: (submitting: boolean) => void;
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

  const resetAll = useCallback(() => {
    clearTokenInput();
    setPhase('paste');
    setSubmitting(false);
    onSubmittingChange?.(false);
    setError(null);
    setNeedsAvaultAuth(false);
    setVaults([]);
  }, [clearTokenInput, onSubmittingChange]);

  const handleOpenChange = useCallback(
    (next: boolean) => {
      if (!next && submitting) return;
      if (!next) resetAll();
      onOpenChange(next);
    },
    [onOpenChange, resetAll, submitting],
  );

  const handleSubmit = useCallback(async () => {
    const rawToken = tokenInputElRef.current?.value.trim() ?? '';
    if (!rawToken || submitting) return;

    setSubmitting(true);
    onSubmittingChange?.(true);
    setError(null);
    setNeedsAvaultAuth(false);
    try {
      const sourceId = newExternalSourceId();
      const replacePayload = replaceSourceId ? { replace_source_id: replaceSourceId } : {};

      const challenge = await api.createVaultSourceChallenge({
        source_id: sourceId,
        ...replacePayload,
      });
      if (!challenge?.ok) {
        if (challenge?.code === 'avault_authorization_required') {
          if (mountedRef.current) setNeedsAvaultAuth(true);
          return;
        }
        if (mountedRef.current) setError(onePasswordErrorMessage(t, challenge));
        return;
      }
      if (
        typeof challenge.public_key !== 'string' ||
        typeof challenge.fingerprint !== 'string' ||
        typeof challenge.nonce !== 'string' ||
        typeof challenge.expires_at_unix !== 'number'
      ) {
        if (mountedRef.current) setError(t('vaults.request.saveFailed'));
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
      if (!mountedRef.current) return;
      if (!res?.ok) {
        if (res?.code === 'avault_authorization_required') {
          setNeedsAvaultAuth(true);
          return;
        }
        setError(onePasswordErrorMessage(t, res));
        return;
      }

      const nextVaults = (res.source?.vaults ?? []).map((v) => ({
        name: v.title,
        count: v.active_items,
      }));
      setVaults(nextVaults);
      setPhase('connected');
      onConnected();
    } catch (err: unknown) {
      if (!mountedRef.current) return;
      const parsed = extractApiError(err);
      if (parsed.code === 'avault_authorization_required') {
        setNeedsAvaultAuth(true);
        return;
      }
      setError(onePasswordErrorMessage(t, parsed));
    } finally {
      // Always empty the token input as soon as the request returns.
      clearTokenInput();
      onSubmittingChange?.(false);
      if (mountedRef.current) setSubmitting(false);
    }
  }, [api, clearTokenInput, onConnected, onSubmittingChange, replaceSourceId, submitting, t]);

  return (
    <VaultOnePasswordConnectView
      open={open}
      onOpenChange={handleOpenChange}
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
      onSubmit={() => {
        void handleSubmit();
      }}
      onDone={() => handleOpenChange(false)}
    />
  );
}
