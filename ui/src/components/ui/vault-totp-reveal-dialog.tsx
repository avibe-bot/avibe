import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Check, CheckCircle2, Clock, Copy, Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { useApi } from '@/context/ApiContext';
import { isAvaultAuthorizationRequired } from '@/lib/useAvaultAuthorization';
import { vaultErrorMessage } from '@/lib/vaultErrors';
import {
  disposeTotpSpec,
  formatTotpCode,
  generateTotpAt,
  parseTotpInput,
  type ParsedTotpSpec,
} from '@/lib/vaultTotp';
import { cn, copyTextToClipboard } from '@/lib/utils';

import { AvaultAuthorizationNotice } from './avault-authorization-notice';
import { Button } from './button';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from './dialog';

/** Compact SVG countdown ring for TOTP time windows, using semantic product color tokens. */
export function TotpCountdownRing({
  remaining,
  period = 30,
  size = 36,
}: {
  remaining: number;
  period?: number;
  size?: number;
}) {
  const { t } = useTranslation();
  const safePeriod = Math.max(1, period);
  const clamped = Math.max(0, Math.min(safePeriod, remaining));
  const stroke = 3;
  const radius = (size - stroke) / 2;
  const circumference = 2 * Math.PI * radius;
  const offset = circumference * (1 - clamped / safePeriod);
  const urgent = clamped <= 5;
  return (
    <div
      className="relative inline-flex shrink-0 items-center justify-center"
      style={{ width: size, height: size }}
    >
      <svg width={size} height={size} viewBox={`0 0 ${size} ${size}`} className="-rotate-90" aria-hidden>
        <circle
          cx={size / 2}
          cy={size / 2}
          r={radius}
          fill="none"
          className="stroke-border"
          strokeWidth={stroke}
        />
        <circle
          cx={size / 2}
          cy={size / 2}
          r={radius}
          fill="none"
          className={urgent ? 'stroke-gold' : 'stroke-mint'}
          strokeWidth={stroke}
          strokeLinecap="round"
          strokeDasharray={circumference}
          strokeDashoffset={offset}
        />
      </svg>
      <span
        className={cn(
          'absolute font-mono text-2xs font-semibold tabular-nums',
          urgent ? 'text-gold-ink' : 'text-foreground',
        )}
      >
        {t('vaults.totp.secondsShort', { seconds: clamped })}
      </span>
    </div>
  );
}

type PreviewMeta =
  | { hasInput: false }
  | { hasInput: true; valid: false; errorCode: string }
  | {
      hasInput: true;
      valid: true;
      issuer: string | null;
      account: string | null;
      algorithmLabel: 'SHA1' | 'SHA256' | 'SHA512';
      digits: 6 | 8;
      period: number;
    };

function previewErrorKey(code: string) {
  switch (code) {
    case 'unsupported_otpauth_kind':
      return 'vaults.totp.previewInvalidHotp' as const;
    case 'unsupported_algorithm':
      return 'vaults.totp.previewInvalidAlgorithm' as const;
    case 'invalid_digits':
      return 'vaults.totp.previewInvalidDigits' as const;
    case 'invalid_period':
      return 'vaults.totp.previewInvalidPeriod' as const;
    default:
      return 'vaults.totp.previewInvalid' as const;
  }
}

/**
 * Click-to-copy live TOTP preview rendered inside creation/edit forms BEFORE saving.
 * Computes the code strictly in browser memory and wipes the parsed key bytes on change/unmount.
 */
export function TotpLivePreviewCard({ rawValue }: { rawValue: string }) {
  const { t } = useTranslation();
  // Extract only non-secret display metadata in useMemo and immediately wipe key bytes.
  // Live code generation parses its own fresh spec inside useEffect so React StrictMode
  // double-invocation never reuses a zeroized Uint8Array.
  const meta = useMemo<PreviewMeta>(() => {
    const trimmed = rawValue.trim();
    if (!trimmed) return { hasInput: false };
    try {
      const parsed = parseTotpInput(trimmed);
      const next: PreviewMeta = {
        hasInput: true,
        valid: true,
        issuer: parsed.issuer,
        account: parsed.account,
        algorithmLabel: parsed.algorithmLabel,
        digits: parsed.digits,
        period: parsed.period,
      };
      disposeTotpSpec(parsed);
      return next;
    } catch (err: unknown) {
      const code = err instanceof Error ? err.message : 'invalid';
      return { hasInput: true, valid: false, errorCode: code };
    }
  }, [rawValue]);

  const [live, setLive] = useState<{ code: string; remaining: number; period: number } | null>(null);
  const [copyState, setCopyState] = useState<'idle' | 'copied' | 'failed'>('idle');
  const copyTimerRef = useRef<number | null>(null);

  useEffect(() => () => {
    if (copyTimerRef.current !== null) {
      window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = null;
    }
  }, []);

  useEffect(() => {
    const trimmed = rawValue.trim();
    if (!trimmed) {
      return undefined;
    }
    let spec: ParsedTotpSpec;
    try {
      spec = parseTotpInput(trimmed);
    } catch {
      return undefined;
    }
    let cancelled = false;
    let cachedCounter = -1;
    let cachedCode = '';
    let cachedExpiresAt = 0;

    const tick = () => {
      const nowSecs = Math.floor(Date.now() / 1000);
      const counter = Math.floor(nowSecs / spec.period);
      if (counter === cachedCounter && nowSecs < cachedExpiresAt && cachedCode) {
        setLive({ code: cachedCode, remaining: Math.max(1, cachedExpiresAt - nowSecs), period: spec.period });
        return;
      }
      cachedCounter = counter;
      void generateTotpAt(spec, nowSecs).then(
        (res) => {
          if (cancelled) return;
          cachedCode = res.code;
          cachedExpiresAt = res.expiresAtUnix;
          setLive({ code: res.code, remaining: res.remainingSeconds, period: res.period });
        },
        () => {
          if (!cancelled) setLive(null);
        },
      );
    };

    tick();
    const timer = window.setInterval(tick, 500);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
      disposeTotpSpec(spec);
    };
  }, [rawValue]);

  if (!meta.hasInput) return null;

  if (!meta.valid) {
    return (
      <div
        role="alert"
        className="rounded-lg border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive-ink"
      >
        {t(previewErrorKey(meta.errorCode))}
      </div>
    );
  }

  const heading =
    meta.issuer && meta.account
      ? t('vaults.totp.parsedWithAccount', { issuer: meta.issuer, account: meta.account })
      : meta.issuer || meta.account
        ? t('vaults.totp.parsedIssuerOnly', { label: meta.issuer ?? meta.account ?? '' })
        : t('vaults.totp.parsedBase32');

  const handleCopy = () => {
    if (!live?.code) return;
    void copyTextToClipboard(live.code).then((ok) => {
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
      setCopyState(ok ? 'copied' : 'failed');
      copyTimerRef.current = window.setTimeout(() => {
        setCopyState('idle');
        copyTimerRef.current = null;
      }, 1800);
    });
  };

  return (
    <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-mint/30 bg-surface px-3 py-2">
      <div className="flex min-w-0 items-center gap-2">
        <CheckCircle2 className="size-4 shrink-0 text-mint-ink" />
        <div className="flex min-w-0 flex-col">
          <span className="truncate text-xs font-medium text-foreground">{heading}</span>
          <span className="text-2xs text-muted">
            {copyState === 'failed'
              ? t('vaults.totp.copyFailed')
              : t('vaults.totp.previewMeta', {
                  algorithm: meta.algorithmLabel,
                  digits: meta.digits,
                  period: meta.period,
                })}
          </span>
        </div>
      </div>
      <div className="flex items-center gap-2">
        <button
          type="button"
          onClick={handleCopy}
          disabled={!live?.code}
          aria-label={t('vaults.totp.copyPreviewAria', { digits: meta.digits })}
          className="inline-flex cursor-pointer items-center gap-2 rounded-lg border border-mint/40 bg-mint-soft/70 px-2.5 py-1 transition-colors hover:bg-mint-soft focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60"
        >
          <span className="font-mono text-lg font-bold tracking-wider text-foreground tabular-nums">
            {live?.code ? formatTotpCode(live.code) : t('vaults.totp.codePlaceholder')}
          </span>
          {copyState === 'copied' ? <Check className="size-3.5 text-mint-ink" /> : <Copy className="size-3.5 text-mint-ink" />}
        </button>
        <TotpCountdownRing remaining={live?.remaining ?? meta.period} period={meta.period} size={34} />
        <span className="sr-only" aria-live="polite">
          {copyState === 'copied'
            ? t('vaults.totp.copiedCode')
            : copyState === 'failed'
              ? t('vaults.totp.copyFailed')
              : ''}
        </span>
      </div>
    </div>
  );
}

export interface VaultTotpRevealViewProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  recordLabel: string;
  code: string | null;
  remainingSeconds: number;
  period: number;
  loading: boolean;
  error: string | null;
  needsAvaultAuthorization?: boolean;
  copied: boolean;
  copyFailed?: boolean;
  onCopy: () => void;
  onRetry: () => void;
}

/** Pure presentational Standard-tier 2FA modal (ui/design: vault/totp/reveal-standard). */
export function VaultTotpRevealDialogView({
  open,
  onOpenChange,
  recordLabel,
  code,
  remainingSeconds,
  period,
  loading,
  error,
  needsAvaultAuthorization = false,
  copied,
  copyFailed = false,
  onCopy,
  onRetry,
}: VaultTotpRevealViewProps) {
  const { t } = useTranslation();
  const safePeriod = Math.max(1, period);
  const clamped = Math.max(0, Math.min(safePeriod, remainingSeconds));
  const progressPct = Math.round((clamped / safePeriod) * 100);
  const urgent = clamped <= 5;
  const canCopy = Boolean(code) && clamped > 0;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-lg">
        <DialogHeader className="flex flex-row items-start gap-3 space-y-0">
          <div className="flex size-10 shrink-0 items-center justify-center rounded-xl bg-mint-soft text-mint-ink">
            <Clock className="size-5" />
          </div>
          <div className="min-w-0 flex-1 space-y-1 text-left">
            <DialogTitle>{t('vaults.totp.dialogTitle')}</DialogTitle>
            <DialogDescription>{t('vaults.totp.dialogSubtitle')}</DialogDescription>
          </div>
        </DialogHeader>

        <div className="flex min-w-0 flex-col gap-4">
          {needsAvaultAuthorization ? <AvaultAuthorizationNotice forceVisible /> : null}

          {error ? (
            <div className="flex flex-col items-center gap-3 rounded-2xl border border-rose/30 bg-rose/5 px-5 py-6 text-center">
              <span className="font-mono text-xs font-semibold text-foreground">{recordLabel}</span>
              <p className="text-sm text-rose">{error}</p>
              <Button type="button" variant="secondary" size="sm" onClick={onRetry}>
                {t('vaults.totp.retryLoad')}
              </Button>
            </div>
          ) : (
            <div className="flex flex-col items-center gap-4 rounded-2xl border border-edge bg-field px-5 py-6">
              <div className="flex items-center gap-2 text-xs text-muted">
                <span className="font-mono font-semibold text-foreground">
                  {t('vaults.totp.recordAndRefresh', {
                    record: recordLabel,
                    seconds: clamped,
                  })}
                </span>
              </div>

              <div className="flex items-center gap-4">
                {loading && !code ? (
                  <div className="flex items-center gap-2 text-sm text-muted">
                    <Loader2 className="size-5 animate-spin text-mint-ink" />
                    <span>{t('vaults.totp.loadingCode')}</span>
                  </div>
                ) : (
                  <>
                    <span className="font-mono text-4xl font-bold leading-none tracking-widest text-foreground tabular-nums">
                      {code ? formatTotpCode(code) : t('vaults.totp.codePlaceholder')}
                    </span>
                    <TotpCountdownRing remaining={clamped} period={safePeriod} size={44} />
                  </>
                )}
              </div>

              <div aria-hidden="true" className="h-1.5 w-full max-w-xs overflow-hidden rounded-full bg-border">
                <div
                  className={cn('h-full rounded-full transition-[width] duration-300', urgent ? 'bg-gold' : 'bg-mint')}
                  style={{ width: `${progressPct}%` }}
                />
              </div>

              <Button
                type="button"
                className="w-full max-w-xs"
                disabled={!canCopy}
                onClick={onCopy}
              >
                {copied ? <Check className="size-4" /> : <Copy className="size-4" />}
                {copied ? t('vaults.totp.copiedCode') : t('vaults.totp.copyCode')}
              </Button>
              {copyFailed ? (
                <p role="alert" className="text-xs text-destructive-ink">{t('vaults.totp.copyFailed')}</p>
              ) : null}
              <span className="sr-only" aria-live="polite">
                {copied ? t('vaults.totp.copiedCode') : copyFailed ? t('vaults.totp.copyFailed') : ''}
              </span>
            </div>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}

/** Wired Standard-tier 2FA modal that fetches live codes from local `avault` and auto-updates every period. */
export function VaultTotpRevealDialog({
  open,
  onOpenChange,
  secretName,
  field,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  secretName: string;
  field: string;
}) {
  const { t } = useTranslation();
  const api = useApi();

  const [code, setCode] = useState<string | null>(null);
  const [period, setPeriod] = useState(30);
  const [deadlineMs, setDeadlineMs] = useState<number | null>(null);
  const [remainingSeconds, setRemainingSeconds] = useState(30);
  const [error, setError] = useState<string | null>(null);
  const [needsAuth, setNeedsAuth] = useState(false);
  const [copyState, setCopyState] = useState<'idle' | 'copied' | 'failed'>('idle');
  const [fetchNonce, setFetchNonce] = useState(0);

  const inFlightRef = useRef(false);
  const openRef = useRef(open);
  const tRef = useRef(t);
  const copyTimerRef = useRef<number | null>(null);
  useEffect(() => {
    openRef.current = open;
  }, [open]);
  useEffect(() => {
    tRef.current = t;
  }, [t]);
  useEffect(() => () => {
    if (copyTimerRef.current !== null) {
      window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = null;
    }
  }, []);

  const loadCode = useCallback(async () => {
    if (!openRef.current || !secretName || inFlightRef.current) return;
    inFlightRef.current = true;
    try {
      const res = await api.generateVaultTotpCode(secretName, { field });
      if (!openRef.current) return;
      if (!res?.ok || !res.code) {
        setNeedsAuth(isAvaultAuthorizationRequired(res));
        setCode(null);
        setDeadlineMs(null);
        setError(vaultErrorMessage(tRef.current, res, tRef.current('vaults.totp.loadFailed')));
        return;
      }
      const nextPeriod = typeof res.period === 'number' && res.period > 0 ? res.period : 30;
      const serverRemaining =
        typeof res.remaining_seconds === 'number' && Number.isFinite(res.remaining_seconds) && res.remaining_seconds > 0
          ? res.remaining_seconds
          : typeof res.expires_at_unix === 'number' && res.expires_at_unix > 0
            ? Math.max(1, res.expires_at_unix - Math.floor(Date.now() / 1000))
            : nextPeriod;
      const nextRemaining = Math.max(1, Math.min(nextPeriod, Math.ceil(serverRemaining)));
      setError(null);
      setNeedsAuth(false);
      setCode(res.code);
      setPeriod(nextPeriod);
      setDeadlineMs(Date.now() + nextRemaining * 1000);
      setRemainingSeconds(nextRemaining);
    } catch (err: unknown) {
      if (!openRef.current) return;
      setNeedsAuth(isAvaultAuthorizationRequired(err));
      setCode(null);
      setDeadlineMs(null);
      setError(vaultErrorMessage(tRef.current, err, tRef.current('vaults.totp.loadFailed')));
    } finally {
      inFlightRef.current = false;
    }
  }, [api, field, secretName]);

  useEffect(() => {
    if (!open || !secretName) return undefined;
    const handle = window.setTimeout(() => {
      void loadCode();
    }, 0);
    return () => {
      window.clearTimeout(handle);
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
        copyTimerRef.current = null;
      }
      setCode(null);
      setDeadlineMs(null);
      setError(null);
      setNeedsAuth(false);
      setCopyState('idle');
    };
  }, [open, secretName, field, fetchNonce, loadCode]);

  useEffect(() => {
    if (!open || !deadlineMs || error) return undefined;
    let timer = 0;
    const tick = () => {
      const left = Math.ceil((deadlineMs - Date.now()) / 1000);
      if (left <= 0) {
        window.clearInterval(timer);
        setRemainingSeconds(0);
        void loadCode();
      } else {
        setRemainingSeconds(left);
      }
    };
    timer = window.setInterval(tick, 500);
    return () => window.clearInterval(timer);
  }, [open, deadlineMs, error, loadCode]);

  const handleCopy = useCallback(() => {
    if (!code || remainingSeconds <= 0) return;
    void copyTextToClipboard(code).then((ok) => {
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
      setCopyState(ok ? 'copied' : 'failed');
      copyTimerRef.current = window.setTimeout(() => {
        setCopyState('idle');
        copyTimerRef.current = null;
      }, 1800);
    });
  }, [code, remainingSeconds]);

  const recordLabel = `${secretName}.${field}`;
  const loading = open && !code && !error;

  return (
    <VaultTotpRevealDialogView
      open={open}
      onOpenChange={onOpenChange}
      recordLabel={recordLabel}
      code={code}
      remainingSeconds={remainingSeconds}
      period={period}
      loading={loading}
      error={error}
      needsAvaultAuthorization={needsAuth}
      copied={copyState === 'copied'}
      copyFailed={copyState === 'failed'}
      onCopy={handleCopy}
      onRetry={() => {
        setError(null);
        setFetchNonce((n) => n + 1);
      }}
    />
  );
}
