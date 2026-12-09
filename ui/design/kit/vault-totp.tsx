// Reference frame for the Protected TOTP reveal surface rendered inside `sandbox.avibe.bot`
// (implemented in `avibe-bot/vault-sandbox#55`; kept as an approved reference here until promotion).
import { Clock, Copy, Eye, Lock, ShieldCheck } from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { TotpCountdownRing } from '@/components/ui/vault-totp-reveal-dialog';

import { useDraft } from './draft';
import { DialogHeading } from './vault-mnemonic/parts';

/** Protected-tier reveal inside the isolated vault-sandbox window (fields + live TOTP). */
export function TotpRevealProtectedSandbox() {
  const d = useDraft();
  return (
    <div className="mx-auto flex w-full max-w-lg flex-col gap-4 rounded-2xl border border-edge bg-popover p-6 shadow-elevation-3">
      <div className="flex items-center justify-between gap-2 rounded-lg border border-mint/30 bg-mint-soft/70 px-3 py-2 text-xs">
        <span className="flex items-center gap-1.5 font-medium text-mint-ink">
          <Lock className="size-3.5" />
          sandbox.avibe.bot
        </span>
        <span className="text-muted">{d('已通过 Passkey 解锁', 'Unlocked with Passkey')}</span>
      </div>

      <DialogHeading
        icon={ShieldCheck}
        title="AWS_ROOT_LOGIN"
        subtitle={d('生产控制台主账号 · 明文与 2FA 密钥仅在当前安全窗口内解密', 'Production console root · Decrypted only inside this secure window')}
      />

      <div className="overflow-hidden rounded-xl border border-edge bg-card">
        <div className="divide-y divide-border">
          <div className="flex items-center justify-between gap-3 px-3.5 py-3">
            <div className="flex min-w-0 flex-col gap-0.5">
              <span className="font-mono text-2xs text-muted">username</span>
              <span className="truncate font-mono text-sm text-foreground">root-ops@example.com</span>
            </div>
            <Button type="button" variant="ghost" size="xs">
              <Copy className="size-3.5" />
              {d('复制', 'Copy')}
            </Button>
          </div>

          <div className="flex items-center justify-between gap-3 px-3.5 py-3">
            <div className="flex min-w-0 flex-col gap-0.5">
              <span className="font-mono text-2xs text-muted">password · {d('默认', 'default')}</span>
              <span className="font-mono text-sm tracking-widest text-foreground">••••••••••••••••</span>
            </div>
            <div className="flex items-center gap-1">
              <Button type="button" variant="ghost" size="xs">
                <Eye className="size-3.5" />
                {d('显示', 'Show')}
              </Button>
              <Button type="button" variant="ghost" size="xs">
                <Copy className="size-3.5" />
                {d('复制', 'Copy')}
              </Button>
            </div>
          </div>

          <div className="flex flex-col gap-2.5 bg-mint-soft/40 px-3.5 py-3.5">
            <div className="flex items-center justify-between gap-2">
              <span className="flex items-center gap-1.5 font-mono text-2xs text-muted">
                totp
                <Badge variant="info" className="px-1.5 py-0 text-2xs">
                  <Clock className="size-2.5" />
                  {d('实时动态码', 'Live 2FA')}
                </Badge>
              </span>
              <span className="font-mono text-2xs text-muted tabular-nums">
                {d('剩余 19 秒', '19s left')}
              </span>
            </div>
            <div className="flex items-center justify-between gap-3">
              <div className="flex items-center gap-3">
                <span className="font-mono text-2xl font-bold tracking-widest text-foreground tabular-nums">
                  719 304
                </span>
                <TotpCountdownRing remaining={19} size={36} />
              </div>
              <Button type="button" variant="secondary" size="sm">
                <Copy className="size-3.5" />
                {d('复制验证码', 'Copy code')}
              </Button>
            </div>
          </div>
        </div>
      </div>

      <div className="flex items-center justify-end gap-2 border-t border-border pt-3">
        <Button type="button" variant="ghost">{d('关闭安全窗口', 'Close window')}</Button>
      </div>
    </div>
  );
}
