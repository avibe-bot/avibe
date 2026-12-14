// Design-only faithful preview of the top-level `sandbox.avibe.bot` confirmation card
// rendered by `vault-sandbox/src/standardUpgradeUi.ts` (signed facts only: action,
// secret name, field count; zero explanatory prose).
import { Fingerprint, Lock } from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';

export interface VaultStandardUpgradeSandboxCardProps {
  secretName: string;
  fieldCount: number;
  compact?: boolean;
}

export function VaultStandardUpgradeSandboxCard({
  secretName,
  fieldCount,
  compact = false,
}: VaultStandardUpgradeSandboxCardProps) {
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
          <h1 className="text-lg font-semibold tracking-tight text-foreground">改为保护档</h1>

          <div className="mt-4 rounded-xl border border-edge bg-field px-4 py-3.5">
            <div className="truncate font-mono text-sm font-semibold text-foreground">{secretName}</div>
            <div className="mt-2 flex flex-wrap gap-1.5">
              <Badge variant="outline" className="font-mono text-2xs">
                {fieldCount} 个字段
              </Badge>
            </div>
          </div>

          <div className="mt-5">
            <Button type="button" className="w-full gap-2">
              <Fingerprint className="size-4" />
              改为保护档
            </Button>
          </div>
        </div>
      </div>
    </div>
  );
}
