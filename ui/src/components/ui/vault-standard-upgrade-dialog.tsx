// Confirmation dialog for one-way Standard -> Protected Vault conversion
// (ui/design: vault/standard-upgrade/*). The two-sentence disclosure appears once
// here where the person decides; the sandbox Passkey card shows only signed facts.
// Signing keys and HD wallets use a transparent two-step confirmation inside this
// same sheet: Step 1 seals a candidate copy, Step 2 verifies it in a fresh sandbox
// instance via a second Passkey tap before destroying the Standard copy.
import { AlertTriangle, Clock, Fingerprint, Loader2, ShieldCheck, Wallet, WalletCards } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Badge } from './badge';
import { Button } from './button';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from './dialog';

export interface VaultStandardUpgradeDialogProps {
  open: boolean;
  secretName: string;
  description?: string | null;
  secretKind?: 'static' | 'keypair';
  isWallet?: boolean;
  accountCount?: number;
  fieldCount: number;
  hasTotp?: boolean;
  tags?: string[];
  step?: 1 | 2;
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
  secretKind = 'static',
  isWallet = false,
  accountCount = 1,
  fieldCount,
  hasTotp = false,
  tags = [],
  step = 1,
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

  const isKeypair = secretKind === 'keypair';
  const isStep2 = isKeypair && step === 2 && !cleanupIncomplete;

  const subtitle = isKeypair
    ? isWallet
      ? accountCount > 1
        ? t('vaults.standardUpgrade.subtitleWalletMany', { count: accountCount })
        : t('vaults.standardUpgrade.subtitleWalletOne')
      : t('vaults.standardUpgrade.subtitleKey')
    : fieldCount > 1
      ? t('vaults.standardUpgrade.subtitleMany', { count: fieldCount })
      : t('vaults.standardUpgrade.subtitleOne');

  const Icon = isWallet ? WalletCards : isKeypair ? Wallet : ShieldCheck;

  return (
    <Dialog open onOpenChange={(next) => { if (!next && !busy) onClose(); }}>
      <DialogContent className="max-w-sm">
        <DialogHeader className="flex-row items-center gap-3 space-y-0 text-left">
          <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-gold-soft text-gold-ink">
            <Icon className="size-4" />
          </div>
          <div className="min-w-0 flex-1">
            <DialogTitle className="truncate font-mono text-base font-semibold">{secretName}</DialogTitle>
            <DialogDescription className="text-xs text-muted">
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

          {isKeypair && !cleanupIncomplete ? (
            <p className="text-xs font-medium text-muted">
              {isStep2 ? t('vaults.standardUpgrade.step2Badge') : t('vaults.standardUpgrade.step1Badge')}
            </p>
          ) : null}

          {cleanupIncomplete ? (
            <div role="alert" className="rounded-xl border border-gold/35 bg-gold-soft/60 p-3.5 text-xs leading-relaxed text-foreground">
              <div className="flex items-start gap-2.5">
                <AlertTriangle className="mt-0.5 size-4 shrink-0 text-gold-ink" />
                <p>
                  {t(
                    isKeypair
                      ? isWallet
                        ? 'vaults.standardUpgrade.cleanupIncompleteWallet'
                        : 'vaults.standardUpgrade.cleanupIncompleteKey'
                      : 'vaults.standardUpgrade.cleanupIncomplete',
                    { name: secretName },
                  )}
                </p>
              </div>
            </div>
          ) : isStep2 ? (
            <div className="rounded-xl border border-mint/35 bg-mint-soft/50 p-3.5 text-xs leading-relaxed text-foreground">
              <div className="flex items-start gap-2.5">
                <ShieldCheck className="mt-0.5 size-4 shrink-0 text-mint-ink" />
                <div className="space-y-2">
                  <p className="font-medium">{t('vaults.standardUpgrade.step2Prompt')}</p>
                  <p className="text-muted">{t('vaults.standardUpgrade.step2StillStandard')}</p>
                </div>
              </div>
            </div>
          ) : (
            <div className="rounded-xl border border-gold/35 bg-gold-soft/60 p-3.5 text-xs leading-relaxed text-foreground">
              <div className="flex items-start gap-2.5">
                <AlertTriangle className="mt-0.5 size-4 shrink-0 text-gold-ink" />
                <div className="space-y-2">
                  <p>
                    {t(
                      isKeypair
                        ? isWallet
                          ? 'vaults.standardUpgrade.walletIrreversibleNote'
                          : 'vaults.standardUpgrade.keyIrreversibleNote'
                        : 'vaults.standardUpgrade.irreversibleNote',
                    )}
                  </p>
                  <p>
                    {t(
                      isKeypair
                        ? isWallet
                          ? 'vaults.standardUpgrade.walletBackupNote'
                          : 'vaults.standardUpgrade.keyBackupNote'
                        : 'vaults.standardUpgrade.backupNote',
                    )}
                  </p>
                </div>
              </div>
            </div>
          )}

          {!cleanupIncomplete && !isStep2 && needsSetup ? (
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
          ) : isStep2 ? (
            <Button type="button" disabled={busy} onClick={onConfirm} className="gap-1.5">
              {busy ? <Loader2 className="size-4 animate-spin" /> : <Fingerprint className="size-4" />}
              {busy ? t('vaults.standardUpgrade.step2Working') : t('vaults.standardUpgrade.step2Confirm')}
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
