// Shipped viewer & no-Passkey setup dialog for Standard-tier owner view & copy
// (ui/design: vault/standard-reveal/*). Values live only in React state while open
// and are wiped on close, unmount, app/tab switch (visibilitychange / pagehide), or 60 s.
import { useCallback, useEffect, useRef, useState } from 'react';
import { Check, Copy, Eye, EyeOff, Fingerprint, KeyRound, Loader2, ShieldCheck } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { RevealedStandardField } from '@/lib/vaultStandardReveal';
import { cn, copyTextToClipboard } from '@/lib/utils';

import { Badge } from './badge';
import { Button } from './button';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from './dialog';

const AUTO_CLEAR_SECONDS = 60;
const COPIED_FEEDBACK_MS = 2000;
const MASK_DOT_INDICES = Array.from({ length: 24 }, (_, idx) => idx);

export interface VaultStandardRevealDialogProps {
  open: boolean;
  secretName: string;
  description?: string | null;
  defaultField: string;
  items: RevealedStandardField[];
  onClose: () => void;
}

function VaultStandardRevealDialogBody({
  secretName,
  description,
  defaultField,
  items,
  onClose,
}: Omit<VaultStandardRevealDialogProps, 'open'>) {
  const { t } = useTranslation();
  const [secondsLeft, setSecondsLeft] = useState(AUTO_CLEAR_SECONDS);
  const [revealedFields, setRevealedFields] = useState<Set<string>>(() => new Set());
  const [copiedField, setCopiedField] = useState<string | null>(null);
  const [hasCopied, setHasCopied] = useState(false);
  const [copyError, setCopyError] = useState(false);
  const copyTimerRef = useRef<number | null>(null);
  const onCloseRef = useRef(onClose);

  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  const clearCopyTimer = useCallback(() => {
    if (copyTimerRef.current !== null) {
      window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = null;
    }
  }, []);

  const handleClose = useCallback(() => {
    clearCopyTimer();
    setRevealedFields(new Set());
    setCopiedField(null);
    setHasCopied(false);
    setCopyError(false);
    onCloseRef.current();
  }, [clearCopyTimer]);

  useEffect(() => {
    if (document.visibilityState === 'hidden') {
      onCloseRef.current();
      return;
    }

    const deadline = Date.now() + AUTO_CLEAR_SECONDS * 1000;
    const tick = window.setInterval(() => {
      const remaining = Math.ceil((deadline - Date.now()) / 1000);
      if (remaining <= 0) {
        window.clearInterval(tick);
        onCloseRef.current();
      } else {
        setSecondsLeft(remaining);
      }
    }, 1000);

    const onVisibilityChange = () => {
      if (document.visibilityState === 'hidden') {
        onCloseRef.current();
      }
    };
    const onPageHide = () => {
      onCloseRef.current();
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
    window.addEventListener('pagehide', onPageHide);
    return () => {
      window.clearInterval(tick);
      document.removeEventListener('visibilitychange', onVisibilityChange);
      window.removeEventListener('pagehide', onPageHide);
      clearCopyTimer();
    };
  }, [clearCopyTimer]);

  const handleCopy = useCallback(async (field: string, value: string) => {
    setCopyError(false);
    try {
      const copied = await copyTextToClipboard(value);
      if (!copied) {
        setCopyError(true);
        return;
      }
      setCopiedField(field);
      setHasCopied(true);
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = window.setTimeout(() => {
        setCopiedField((curr) => (curr === field ? null : curr));
        copyTimerRef.current = null;
      }, COPIED_FEEDBACK_MS);
    } catch {
      setCopyError(true);
    }
  }, []);

  const toggleReveal = useCallback((field: string) => {
    setRevealedFields((prev) => {
      const next = new Set(prev);
      if (next.has(field)) next.delete(field);
      else next.add(field);
      return next;
    });
  }, []);

  const multiField = items.length > 1;
  const subtitle = description
    ? t('vaults.standardReveal.subtitleWithDesc', { description })
    : t('vaults.standardReveal.subtitleDefault');

  return (
    <Dialog open onOpenChange={(next) => { if (!next) handleClose(); }}>
      <DialogContent className="max-w-sm">
        <div className="flex items-center justify-between gap-2 rounded-lg border border-mint/30 bg-mint-soft/70 px-3 py-2 text-xs">
          <span className="flex items-center gap-1.5 font-medium text-mint-ink">
            <ShieldCheck className="size-3.5 shrink-0" />
            {t('vaults.standardReveal.verifiedBanner')}
          </span>
          <span className="font-mono text-2xs text-muted tabular-nums">
            {t('vaults.standardReveal.clearsIn', { seconds: secondsLeft })}
          </span>
        </div>

        <DialogHeader className="flex-row items-center gap-3 space-y-0 text-left">
          <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-accent/10 text-accent-ink">
            <KeyRound className="size-4" />
          </div>
          <div className="min-w-0 flex-1">
            <DialogTitle className="truncate font-mono text-base font-semibold">{secretName}</DialogTitle>
            <DialogDescription className="truncate text-xs text-muted">{subtitle}</DialogDescription>
          </div>
        </DialogHeader>

        <div className="max-h-[46vh] overflow-y-auto rounded-xl border border-edge bg-card">
          <div className="divide-y divide-border">
            {items.map((item) => {
              const revealed = revealedFields.has(item.field);
              const copied = copiedField === item.field;
              const isDefault = multiField && item.field === defaultField;
              const fieldLabel = isDefault
                ? t('vaults.standardReveal.fieldWithDefault', { field: item.field })
                : item.field;
              return (
                <div key={item.field} className="flex flex-col gap-2.5 px-3.5 py-3">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono text-2xs text-muted">{fieldLabel}</span>
                    {revealed ? (
                      <Badge variant="outline" className="px-1.5 py-0 text-2xs text-muted">
                        {t('vaults.standardReveal.visibleBadge')}
                      </Badge>
                    ) : null}
                  </div>

                  <div
                    className={cn(
                      'rounded-lg border border-edge bg-field px-3 py-2 font-mono text-sm text-foreground',
                      revealed ? 'whitespace-pre-wrap break-all select-all' : 'flex items-center gap-1.5 py-3 select-none',
                    )}
                    data-testid={`standard-reveal-value-${item.field}`}
                  >
                    {revealed ? (
                      item.value
                    ) : (
                      MASK_DOT_INDICES.map((dot) => (
                        <span
                          key={dot}
                          aria-hidden="true"
                          className="size-1.5 shrink-0 rounded-full bg-muted/80"
                        />
                      ))
                    )}
                  </div>

                  <div className="grid grid-cols-2 gap-2">
                    <Button
                      type="button"
                      size="sm"
                      variant={copied ? 'secondary' : 'default'}
                      className={cn(
                        'w-full',
                        copied && 'border border-mint/40 bg-mint-soft text-mint-ink hover:bg-mint-soft',
                      )}
                      onClick={() => void handleCopy(item.field, item.value)}
                    >
                      {copied ? <Check className="size-3.5" /> : <Copy className="size-3.5" />}
                      {copied ? t('vaults.standardReveal.copied') : t('vaults.standardReveal.copy')}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      className="w-full"
                      onClick={() => toggleReveal(item.field)}
                    >
                      {revealed ? <EyeOff className="size-3.5" /> : <Eye className="size-3.5" />}
                      {revealed ? t('vaults.standardReveal.hide') : t('vaults.standardReveal.show')}
                    </Button>
                  </div>
                </div>
              );
            })}
          </div>
        </div>

        {copyError ? (
          <p role="alert" className="text-xs text-destructive-ink">
            {t('vaults.standardReveal.copyFailed')}
          </p>
        ) : (
          <p className="text-xs leading-relaxed text-muted">
            {hasCopied ? t('vaults.standardReveal.copiedHint') : t('vaults.standardReveal.memoryHint')}
          </p>
        )}

        <div className="flex justify-end border-t border-border pt-2">
          <Button type="button" variant="ghost" size="sm" onClick={handleClose}>
            {t('vaults.standardReveal.close')}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}

export function VaultStandardRevealDialog({
  open,
  secretName,
  description,
  defaultField,
  items,
  onClose,
}: VaultStandardRevealDialogProps) {
  if (!open) return null;
  const resetKey = `${secretName}:${items.map((item) => item.field).join(',')}`;
  return (
    <VaultStandardRevealDialogBody
      key={resetKey}
      secretName={secretName}
      description={description}
      defaultField={defaultField}
      items={items}
      onClose={onClose}
    />
  );
}

export interface VaultStandardRevealSetupDialogProps {
  open: boolean;
  secretName: string;
  busy?: boolean;
  error?: string | null;
  onStartSetup: () => void;
  onClose: () => void;
}

export function VaultStandardRevealSetupDialog({
  open,
  secretName,
  busy = false,
  error = null,
  onStartSetup,
  onClose,
}: VaultStandardRevealSetupDialogProps) {
  const { t } = useTranslation();
  return (
    <Dialog open={open} onOpenChange={(next) => { if (!next && !busy) onClose(); }}>
      <DialogContent className="max-w-sm">
        <DialogHeader className="flex-row items-center gap-3 space-y-0 text-left">
          <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-accent/10 text-accent-ink">
            <Fingerprint className="size-4" />
          </div>
          <div className="min-w-0 flex-1">
            <DialogTitle className="text-base font-semibold">{t('vaults.standardReveal.setupTitle')}</DialogTitle>
            <DialogDescription className="truncate font-mono text-xs text-muted">{secretName}</DialogDescription>
          </div>
        </DialogHeader>

        <p className="text-sm leading-relaxed text-muted">
          {t('vaults.standardReveal.setupBody')}
        </p>

        {error ? (
          <p role="alert" className="text-xs text-destructive-ink">{error}</p>
        ) : null}

        <div className="flex flex-col gap-2">
          <Button type="button" className="w-full" disabled={busy} onClick={onStartSetup}>
            {busy ? <Loader2 className="size-4 animate-spin" /> : <Fingerprint className="size-4" />}
            {t('vaults.standardReveal.setupAction')}
          </Button>
          <Button type="button" variant="ghost" className="w-full" disabled={busy} onClick={onClose}>
            {t('common.cancel')}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
