// Design-only faithful preview of the top-level `sandbox.avibe.bot` confirmation cards
// rendered by `vault-sandbox/src/standardUpgradeUi.ts` (static/TOTP) and
// `vault-sandbox/src/standardUpgradeKeyUi.ts` (signing keys & HD wallets, 2-step flow).
// Displays signed facts only (action, name, count/kind, full wrapping monospace addresses;
// never middle-truncated, never transaction-signing styling).
import { Fingerprint, Lock } from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';

export interface VaultStandardUpgradeKeyFacts {
  mode: 'keypair-secp256k1' | 'keypair-ed25519' | 'hd-seed';
  enabledAccountCount?: number;
  addresses: {
    eth?: string;
    btc_taproot?: string;
    solana?: string;
  };
}

export interface VaultStandardUpgradeSandboxCardProps {
  secretName: string;
  fieldCount?: number;
  keyFacts?: VaultStandardUpgradeKeyFacts;
  step?: 1 | 2;
  compact?: boolean;
}

export function VaultStandardUpgradeSandboxCard({
  secretName,
  fieldCount,
  keyFacts,
  step = 1,
  compact = false,
}: VaultStandardUpgradeSandboxCardProps) {
  const isVerifyStep = Boolean(keyFacts && step === 2);
  const title = isVerifyStep ? '改为保护档 · 试签确认' : '改为保护档';
  const subtitle = isVerifyStep ? '这不是一笔交易：只用新密钥试签一次，确认它能用。' : null;
  const confirmLabel = isVerifyStep ? '确认试签' : '改为保护档';

  const addressRows: Array<{ label: string; value: string }> = [];
  if (keyFacts?.addresses.eth) addressRows.push({ label: 'ETH', value: keyFacts.addresses.eth });
  if (keyFacts?.addresses.btc_taproot) addressRows.push({ label: 'BTC', value: keyFacts.addresses.btc_taproot });
  if (keyFacts?.addresses.solana) addressRows.push({ label: 'SOL', value: keyFacts.addresses.solana });

  return (
    <div className="flex h-full w-full flex-col bg-canvas text-foreground">
      <div className="flex items-center justify-center gap-1.5 border-b border-edge bg-surface px-4 py-2.5 text-xs text-muted">
        <Lock className="size-3.5 text-mint-ink" />
        <span className="font-mono font-medium text-foreground">sandbox.avibe.bot</span>
      </div>
      <div className="flex flex-1 items-center justify-center p-5">
        <div
          className={`w-full ${compact ? 'max-w-[330px]' : 'max-w-[380px]'} rounded-2xl border border-edge bg-surface p-6 shadow-elevation-2`}
        >
          <h1 className="text-lg font-semibold tracking-tight text-foreground">{title}</h1>
          {subtitle ? (
            <p className="mt-1.5 text-xs leading-relaxed text-muted">{subtitle}</p>
          ) : null}

          <div className="mt-4 rounded-xl border border-edge bg-field px-4 py-3.5">
            <div className="truncate font-mono text-sm font-semibold text-foreground">{secretName}</div>
            <div className="mt-2 flex flex-wrap gap-1.5">
              {keyFacts ? (
                <>
                  <Badge variant="outline" className="text-2xs">
                    {keyFacts.mode === 'hd-seed' ? '钱包' : '签名密钥'}
                  </Badge>
                  {keyFacts.mode === 'hd-seed' && keyFacts.enabledAccountCount !== undefined ? (
                    <Badge variant="outline" className="font-mono text-2xs">
                      {keyFacts.enabledAccountCount} 个账户
                    </Badge>
                  ) : null}
                </>
              ) : (
                <Badge variant="outline" className="font-mono text-2xs">
                  {fieldCount ?? 1} 个字段
                </Badge>
              )}
            </div>

            {addressRows.length > 0 ? (
              <div className="mt-3 space-y-2 border-t border-edge pt-2.5">
                {addressRows.map((row) => (
                  <div key={row.label} className="flex flex-col gap-0.5">
                    <span className="text-[10px] font-semibold tracking-wider text-muted">{row.label}</span>
                    <span className="break-all font-mono text-[11px] leading-snug text-foreground">{row.value}</span>
                  </div>
                ))}
              </div>
            ) : null}
          </div>

          <div className="mt-5">
            <Button type="button" className="w-full gap-2">
              <Fingerprint className="size-4" />
              {confirmLabel}
            </Button>
          </div>
        </div>
      </div>
    </div>
  );
}
