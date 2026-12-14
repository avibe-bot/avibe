// Confirmation dialog for one-way Standard -> Protected Vault conversion
// (ui/design: vault/standard-upgrade/*). The two-sentence disclosure appears once
// here where the person decides; the sandbox Passkey card shows only signed facts.
import { AlertTriangle, Clock, Fingerprint, Loader2, ShieldCheck } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Badge } from './badge';
import { Button } from './button';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from './dialog';

export interface VaultStandardUpgradeDialogProps {
  open: boolean;
  secretName: string;
  description?: string | null;
  fieldCount: number;
  hasTotp?: boolean;
  tags?: string[];
  needsSetup?: boolean;
  cleanupIncomplete?: boolean;
  busy?: boolean;
  error?: string | null;
  onConfirm: () => void;
  onRetryCleanup?: () => void;
  onClose: () => void;
}

export function VaultStandardUpgradeDialog({
  open,
  secretName,
  fieldCount,
  hasTotp = false,
  tags = [],
  needsSetup = false,
  cleanupIncomplete = false,
  busy = false,
  error = null,
  onConfirm,
  onRetryCleanup,
  onClose,
}: VaultStandardUpgradeDialogProps) {
  const { t } = useTranslation();
  if (!open) return null;

  const subtitle = fieldCount > 1
    ? t('vaults.standardUpgrade.subtitleMany', { count: fieldCount })
    : t('vaults.standardUpgrade.subtitleOne');

  return (
    <Dialog open onOpenChange={(next) => { if (!next && !busy) onClose(); }}>
      <DialogContent className="max-w-sm">
        <DialogHeader className="flex-row items-center gap-3 space-y-0 text-left">
          <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-gold-soft text-gold-ink">
            <ShieldCheck className="size-4" />
          </div>
          <div className="min-w-0 flex-1">
            <DialogTitle className="truncate font-mono text-base font-semibold">{secretName}</DialogTitle>
            <DialogDescription className="truncate text-xs text-muted">
              {subtitle}
            </DialogDescription>
          </div>
        </DialogHeader>

        <div className="space-y-3">
          {(hasTotp || tags.length > 0) ? (
            <div className="flex flex-wrap items-center gap-1.5">
              {hasTotp ? (
                <Badge variant="info" className="gap-1">
                  <Clock className="size-3" />
                  {t('vaults.standardUpgrade.includesTotp')}
                </Badge>
              ) : null}
              {tags.map((tag) => (
                <Badge key={tag} variant="outline" className="font-mono text-2xs">
                  {tag}
                </Badge>
              ))}
            </div>
          ) : null}

          {cleanupIncomplete ? (
            <div role="alert" className="rounded-xl border border-gold/35 bg-gold-soft/60 p-3.5 text-xs leading-relaxed text-foreground">
              <div className="flex items-start gap-2.5">
                <AlertTriangle className="mt-0.5 size-4 shrink-0 text-gold-ink" />
                <p>{t('vaults.standardUpgrade.cleanupIncomplete', { name: secretName })}</p>
              </div>
            </div>
          ) : (
            <div className="rounded-xl border border-gold/35 bg-gold-soft/60 p-3.5 text-xs leading-relaxed text-foreground">
              <div className="flex items-start gap-2.5">
                <AlertTriangle className="mt-0.5 size-4 shrink-0 text-gold-ink" />
                <div className="space-y-2">
                  <p>{t('vaults.standardUpgrade.irreversibleNote')}</p>
                  <p>{t('vaults.standardUpgrade.backupNote')}</p>
                </div>
              </div>
            </div>
          )}

          {!cleanupIncomplete && needsSetup ? (
            <p className="rounded-lg border border-edge bg-field px-3 py-2 text-xs text-muted">
              {t('vaults.standardUpgrade.setupHint')}
            </p>
          ) : null}

          {error ? (
            <p role="alert" className="rounded-lg border border-destructive/30 bg-destructive-soft/60 px-3 py-2 text-xs text-destructive-ink">
              {error}
            </p>
          ) : null}
        </div>

        <DialogFooter className="gap-2 sm:gap-2">
          <Button type="button" variant="outline" disabled={busy} onClick={onClose}>
            {cleanupIncomplete ? t('vaults.standardUpgrade.close') : t('vaults.standardUpgrade.cancel')}
          </Button>
          {cleanupIncomplete ? (
            <Button type="button" disabled={busy} onClick={onRetryCleanup} className="gap-1.5">
              {busy ? <Loader2 className="size-4 animate-spin" /> : <ShieldCheck className="size-4" />}
              {busy ? t('vaults.standardUpgrade.retryingCleanup') : t('vaults.standardUpgrade.retryCleanup')}
            </Button>
          ) : (
            <Button type="button" disabled={busy} onClick={onConfirm} className="gap-1.5">
              {busy ? <Loader2 className="size-4 animate-spin" /> : <Fingerprint className="size-4" />}
              {busy ? t('vaults.standardUpgrade.working') : t('vaults.standardUpgrade.confirm')}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
