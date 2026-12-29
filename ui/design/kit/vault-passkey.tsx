// sandbox.avibe.bot cards for 1-for-1 Passkey change (ui/design: vault/passkey/change-tap*,
// vault/passkey/phone-change-tap1). All Avibe-side settings, reset, change, and lost-passkey
// frames have shipped and render the real components directly.
import type { ReactNode } from 'react';
import clsx from 'clsx';
import { Fingerprint, Lock } from 'lucide-react';

import { Button } from '@/components/ui/button';

/** The security window around its card, with the address the browser shows for it. */
export function SandboxScreen({ children }: { children: ReactNode }) {
  return (
    <div className="flex h-full w-full flex-col bg-background text-foreground">
      <div className="flex items-center justify-center gap-1.5 border-b border-edge bg-surface px-4 py-2.5 text-xs text-muted">
        <Lock className="size-3.5 text-mint-ink" />
        <span className="font-mono font-medium text-foreground">sandbox.avibe.bot</span>
      </div>
      <div className="flex flex-1 items-center justify-center p-5">{children}</div>
    </div>
  );
}

export function SandboxCard({
  title,
  step,
  host,
  facts,
  button,
  phone = false,
}: {
  title: string;
  step: string;
  host: string;
  facts: { label: string; value: string }[];
  button: string;
  phone?: boolean;
}) {
  return (
    <SandboxScreen>
      <div
        className={clsx(
          'w-full rounded-2xl border border-edge bg-surface p-6 shadow-elevation-2',
          phone ? 'max-w-xs' : 'max-w-sm',
        )}
      >
        <span className="text-xs font-medium text-muted">{step}</span>
        <h1 className="mt-1 text-lg font-semibold tracking-tight">{title}</h1>
        <dl className="mt-4 flex flex-col gap-2.5 border-t border-edge pt-3.5">
          <div className="flex flex-col gap-0.5">
            <dt className="text-passkey-label font-semibold tracking-wider text-muted">保险库</dt>
            <dd className="font-mono text-passkey-body text-foreground">{host}</dd>
          </div>
          {facts.map((f) => (
            <div key={f.label} className="flex flex-col gap-0.5">
              <dt className="text-passkey-label font-semibold tracking-wider text-muted">{f.label}</dt>
              <dd className="text-passkey-body text-foreground">{f.value}</dd>
            </div>
          ))}
        </dl>
        <Button type="button" className="mt-5 w-full gap-2">
          <Fingerprint className="size-4" />
          {button}
        </Button>
      </div>
    </SandboxScreen>
  );
}
