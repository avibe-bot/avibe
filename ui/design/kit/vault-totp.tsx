// Proposed UI for Vault TOTP 2FA codes (P2 of multi-field secrets, ui/design: vault/totp/*).
// Built exclusively from product tokens and src/components/ui primitives; copy uses useDraft().
import type { ReactNode } from 'react';
import {
  CheckCircle2,
  ChevronRight,
  Clock,
  Copy,
  Eye,
  KeyRound,
  LayoutTemplate,
  Lock,
  MoreHorizontal,
  Pencil,
  Plus,
  QrCode,
  ShieldCheck,
  Trash2,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { SegmentedRadio } from '@/components/ui/segmented';
import { cn } from '@/lib/utils';

import { useDraft } from './draft';
import { DialogHeading, Notice, TierCards } from './vault-mnemonic/parts';

const noop = () => {};

/** Compact SVG ring countdown for 30s TOTP windows, using semantic product color tokens. */
function TotpCountdownRing({ remaining, period = 30, size = 36 }: { remaining: number; period?: number; size?: number }) {
  const stroke = 3;
  const radius = (size - stroke) / 2;
  const circumference = 2 * Math.PI * radius;
  const progress = Math.max(0, Math.min(1, remaining / period));
  const offset = circumference * (1 - progress);
  const urgent = remaining <= 5;
  return (
    <div className="relative inline-flex shrink-0 items-center justify-center" style={{ width: size, height: size }}>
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
      <span className={cn('absolute font-mono text-[11px] font-semibold tabular-nums', urgent ? 'text-gold-ink' : 'text-foreground')}>
        {remaining}s
      </span>
    </div>
  );
}

/** Dialog shell matching VaultSecretDialog. */
export function TotpDialogFrame({
  icon = KeyRound,
  title,
  subtitle,
  wide = false,
  children,
}: {
  icon?: typeof KeyRound;
  title: string;
  subtitle: ReactNode;
  wide?: boolean;
  children: ReactNode;
}) {
  return (
    <Dialog open onOpenChange={noop}>
      <DialogContent keepOnOutsideClick className={cn(wide ? 'max-w-xl' : 'max-w-lg')}>
        <DialogTitle className="sr-only">{title}</DialogTitle>
        <DialogHeading icon={icon} title={title} subtitle={subtitle} />
        {children}
      </DialogContent>
    </Dialog>
  );
}

/** 1. Create form with Login + 2FA template, QR/URI input, and instant verification preview. */
export function TotpCreateForm() {
  const { t } = useTranslation();
  const d = useDraft();
  return (
    <div className="flex min-w-0 flex-col gap-4">
      <TierCards value="standard" />

      {/* Secret Name */}
      <div className="flex flex-col gap-1.5">
        <span className="text-[13px] font-medium text-foreground">{t('vaults.dialog.name')}</span>
        <Input value="GITHUB_LOGIN" readOnly className="font-mono text-[13px]" />
      </div>

      {/* Multi-field list with Login + 2FA template */}
      <div className="flex flex-col gap-1.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="flex items-center gap-2 text-[13px] font-medium text-foreground">
            {t('vaults.fields.title')}
            <span className="rounded-md bg-surface-3 px-1.5 text-[11px] font-semibold tabular-nums text-muted">3</span>
          </span>
          <Button type="button" variant="ghost" size="xs" className="text-muted">
            <LayoutTemplate className="size-3.5" />
            {d('模板：登录 + 2FA', 'Template: Login + 2FA')}
          </Button>
        </div>

        <div className="overflow-hidden rounded-xl border border-edge bg-card shadow-elevation-0">
          <div className="divide-y divide-border">
            {/* username row */}
            <div className="flex flex-col gap-1.5 px-3 py-2.5 sm:flex-row sm:items-center sm:gap-2">
              <div className="flex items-center gap-1.5 sm:w-[34%] sm:shrink-0">
                <span className="font-mono text-[13px] text-foreground">username</span>
              </div>
              <Input value="alex@example.com" readOnly className="h-8 flex-1 font-mono text-[13px]" />
            </div>

            {/* password row (default) */}
            <div className="flex flex-col gap-1.5 px-3 py-2.5 sm:flex-row sm:items-center sm:gap-2">
              <div className="flex items-center gap-1.5 sm:w-[34%] sm:shrink-0">
                <span className="font-mono text-[13px] text-foreground">password</span>
                <Badge variant="success" className="px-2">{t('vaults.fields.default')}</Badge>
              </div>
              <div className="relative flex flex-1 items-center">
                <Input type="password" value="••••••••••••••" readOnly className="h-8 flex-1 pr-8 font-mono text-[13px]" />
                <Eye className="pointer-events-none absolute right-2.5 size-3.5 text-muted" />
              </div>
            </div>

            {/* TOTP row (highlighted proposed design) */}
            <div className="flex flex-col gap-2 bg-mint/[0.04] px-3 py-3">
              <div className="flex flex-col gap-1.5 sm:flex-row sm:items-center sm:gap-2">
                <div className="flex flex-wrap items-center gap-1.5 sm:w-[34%] sm:shrink-0">
                  <span className="font-mono text-[13px] font-medium text-foreground">totp</span>
                  <Badge variant="info" className="px-2">
                    <Clock className="size-3" />
                    {d('2FA 动态码', '2FA code')}
                  </Badge>
                </div>
                <div className="flex min-w-0 flex-1 items-center gap-1.5">
                  <Input
                    value="otpauth://totp/GitHub:alex@example.com?secret=JBSW••••3PXP"
                    readOnly
                    className="h-8 min-w-0 flex-1 font-mono text-[12px]"
                  />
                  <Button type="button" variant="secondary" size="sm" className="h-8 shrink-0 px-2.5">
                    <QrCode className="size-3.5" />
                    <span className="hidden sm:inline">{d('扫二维码', 'Scan QR')}</span>
                  </Button>
                </div>
              </div>

              {/* Instant live verification strip so user checks the code BEFORE saving */}
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-mint/30 bg-surface px-3 py-2">
                <div className="flex min-w-0 items-center gap-2">
                  <CheckCircle2 className="size-4 shrink-0 text-mint-ink" />
                  <div className="flex min-w-0 flex-col">
                    <span className="truncate text-xs font-medium text-foreground">
                      {d('已识别 · GitHub (alex@example.com)', 'Parsed · GitHub (alex@example.com)')}
                    </span>
                    <span className="text-[11px] text-muted">
                      {d('SHA1 · 6 位 / 30 秒 · 点击动态码可直接复制完成绑定', 'SHA1 · 6 digits / 30s · Click code to copy & finish 2FA setup')}
                    </span>
                  </div>
                </div>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    aria-label={d('复制当前 6 位动态码', 'Copy current 6-digit code')}
                    className="inline-flex items-center gap-2 rounded-lg border border-mint/40 bg-mint-soft/70 px-2.5 py-1 transition-colors hover:bg-mint-soft focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    <span className="font-mono text-[18px] font-bold tracking-[0.14em] text-foreground tabular-nums">
                      482 910
                    </span>
                    <Copy className="size-3.5 text-mint-ink" />
                  </button>
                  <TotpCountdownRing remaining={23} size={34} />
                </div>
              </div>
            </div>
          </div>
          <button
            type="button"
            className="flex w-full items-center gap-1.5 border-t border-dashed border-border-strong px-4 py-2.5 text-[13px] font-medium text-mint-ink transition-colors hover:bg-mint-soft"
          >
            <Plus className="size-4" />
            {t('vaults.fields.add')}
          </button>
        </div>
      </div>

      <Notice tone="neutral" icon={ShieldCheck}>
        {d(
          '原始 2FA 密钥会加密锁在本地 avault 中；Agent 调用时只拿到当下 30 秒有效的一次性动态码，拿不到原始密钥。',
          'The 2FA seed stays encrypted inside local avault. Agents receive only the current 30-second one-time code, never the seed.',
        )}
      </Notice>

      <div className="flex items-center justify-end gap-2 border-t border-border pt-3">
        <Button type="button" variant="ghost">{t('vaults.dialog.cancel')}</Button>
        <Button type="button">{t('vaults.dialog.save')}</Button>
      </div>
    </div>
  );
}

/** 2. Vault inventory rows showing TOTP field chips and the row menu action. */
export function TotpInventoryWithMenu() {
  const { t } = useTranslation();
  const d = useDraft();
  return (
    <div className="mx-auto flex w-full max-w-[1100px] flex-col gap-3 py-4">
      <ul className="flex flex-col gap-2.5">
        {/* Standard secret with open row menu */}
        <li className="relative flex flex-wrap items-center gap-x-3.5 gap-y-2 rounded-xl border border-edge bg-surface px-4 py-3 shadow-elevation-0 md:flex-nowrap">
          <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-accent/10 text-accent-ink">
            <KeyRound className="size-4" />
          </div>
          <div className="flex min-w-0 flex-1 flex-col gap-1">
            <div className="flex flex-wrap items-center gap-2">
              <span className="truncate font-mono text-sm font-semibold text-foreground">GITHUB_LOGIN</span>
              <Badge variant="secondary">{t('vaults.standard')}</Badge>
            </div>
            <span className="truncate text-xs text-muted">
              {d('团队 GitHub 发布账号 · 已使用 18 次 · 12 分钟前', 'Team GitHub release login · Used 18 times · 12m ago')}
            </span>
            <div className="flex flex-wrap gap-1">
              <Badge variant="outline" className="font-mono">username</Badge>
              <Badge variant="outline" className="font-mono">password · {t('vaults.fields.default')}</Badge>
              <button
                type="button"
                aria-label={d('查看 GITHUB_LOGIN 的 2FA 验证码', 'View 2FA code for GITHUB_LOGIN')}
                className="inline-flex cursor-pointer items-center gap-1 rounded-full border border-cyan/50 bg-cyan-soft px-2.5 py-0.5 font-mono text-[11px] font-semibold text-cyan-ink transition-colors hover:border-cyan hover:bg-cyan/20"
              >
                <Clock className="size-3" />
                totp
                <ChevronRight className="size-3 opacity-75" />
              </button>
            </div>
          </div>
          <div className="flex items-center gap-1.5">
            <Badge variant="outline">dev</Badge>
            <Button variant="secondary" size="icon" aria-label={t('vaults.rowActions')}>
              <MoreHorizontal className="size-4" />
            </Button>
          </div>

          {/* Open popover menu visual anchored to the right */}
          <div
            role="menu"
            className="absolute right-4 top-[calc(100%-6px)] z-20 w-56 rounded-xl border border-edge bg-popover p-1 shadow-elevation-3"
          >
            <div className="flex w-full items-center gap-2 rounded-md bg-mint-soft/70 px-2.5 py-2 text-left text-sm font-medium text-foreground">
              <Clock className="size-4 text-mint-ink" />
              {d('查看 2FA 验证码', 'View 2FA code')}
            </div>
            <div className="my-1 h-px bg-border" />
            <div className="flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left text-sm text-foreground">
              <Pencil className="size-4 text-muted" />
              {t('vaults.editSecret')}
            </div>
            <div className="flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left text-sm text-destructive-ink">
              <Trash2 className="size-4" />
              {t('vaults.delete')}
            </div>
          </div>
        </li>

        {/* Protected secret below */}
        <li className="flex flex-wrap items-center gap-x-3.5 gap-y-2 rounded-xl border border-edge bg-surface px-4 py-3 shadow-elevation-0 md:flex-nowrap">
          <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-accent/10 text-accent-ink">
            <KeyRound className="size-4" />
          </div>
          <div className="flex min-w-0 flex-1 flex-col gap-1">
            <div className="flex flex-wrap items-center gap-2">
              <span className="truncate font-mono text-sm font-semibold text-foreground">AWS_ROOT_LOGIN</span>
              <Badge variant="warning">{t('vaults.protected')}</Badge>
            </div>
            <span className="truncate text-xs text-muted">
              {d('生产控制台主账号 · 每次访问需 Passkey 批准', 'Production console root · Passkey required')}
            </span>
            <div className="flex flex-wrap gap-1">
              <Badge variant="outline" className="font-mono">username</Badge>
              <Badge variant="outline" className="font-mono">password · {t('vaults.fields.default')}</Badge>
              <button
                type="button"
                aria-label={d('在安全窗口查看 AWS_ROOT_LOGIN 的 2FA 验证码', 'Open secure window for AWS_ROOT_LOGIN 2FA code')}
                className="inline-flex cursor-pointer items-center gap-1 rounded-full border border-cyan/50 bg-cyan-soft px-2.5 py-0.5 font-mono text-[11px] font-semibold text-cyan-ink transition-colors hover:border-cyan hover:bg-cyan/20"
              >
                <Clock className="size-3" />
                totp
                <ChevronRight className="size-3 opacity-75" />
              </button>
            </div>
          </div>
          <div className="flex items-center gap-1.5">
            <Badge variant="outline">prod</Badge>
            <Button variant="ghost" size="icon" aria-label={t('vaults.rowActions')}>
              <MoreHorizontal className="size-4" />
            </Button>
          </div>
        </li>
      </ul>
    </div>
  );
}

/** 3. Standard-tier on-demand TOTP viewer dialog (auto-refreshes each 30s window while open; seed stays inside avault). */
export function TotpRevealStandardBody() {
  const d = useDraft();
  return (
    <div className="flex min-w-0 flex-col gap-4">
      <div className="flex flex-col items-center gap-4 rounded-2xl border border-edge bg-field px-5 py-6">
        <div className="flex items-center gap-2 text-xs text-muted">
          <span className="font-mono font-semibold text-foreground">GITHUB_LOGIN.totp</span>
          <span>·</span>
          <span>{d('剩余 23 秒自动更新', 'Refreshes in 23s')}</span>
        </div>

        <div className="flex items-center gap-4">
          <span className="font-mono text-[38px] font-bold leading-none tracking-[0.18em] text-foreground tabular-nums">
            482 910
          </span>
          <TotpCountdownRing remaining={23} size={44} />
        </div>

        {/* Linear bar for quick peripheral glance */}
        <div className="h-1.5 w-full max-w-xs overflow-hidden rounded-full bg-border">
          <div className="h-full w-[76%] rounded-full bg-mint" />
        </div>

        <Button type="button" className="w-full max-w-xs">
          <Copy className="size-4" />
          {d('复制验证码', 'Copy code')}
        </Button>
      </div>
    </div>
  );
}

/** 4. Protected-tier reveal inside the isolated vault-sandbox window (fields + live TOTP). */
export function TotpRevealProtectedSandbox() {
  const d = useDraft();
  return (
    <div className="mx-auto flex w-full max-w-lg flex-col gap-4 rounded-2xl border border-edge bg-popover p-6 shadow-elevation-3">
      {/* Sandbox origin trust bar */}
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
          {/* username */}
          <div className="flex items-center justify-between gap-3 px-3.5 py-3">
            <div className="flex min-w-0 flex-col gap-0.5">
              <span className="font-mono text-[11px] text-muted">username</span>
              <span className="truncate font-mono text-[13px] text-foreground">root-ops@example.com</span>
            </div>
            <Button type="button" variant="ghost" size="xs">
              <Copy className="size-3.5" />
              {d('复制', 'Copy')}
            </Button>
          </div>

          {/* password */}
          <div className="flex items-center justify-between gap-3 px-3.5 py-3">
            <div className="flex min-w-0 flex-col gap-0.5">
              <span className="font-mono text-[11px] text-muted">password · {d('默认', 'default')}</span>
              <span className="font-mono text-[13px] tracking-widest text-foreground">••••••••••••••••</span>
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

          {/* Live TOTP block inside sandbox */}
          <div className="flex flex-col gap-2.5 bg-mint/[0.05] px-3.5 py-3.5">
            <div className="flex items-center justify-between gap-2">
              <span className="flex items-center gap-1.5 font-mono text-[11px] text-muted">
                totp
                <Badge variant="info" className="px-1.5 py-0 text-[10px]">
                  <Clock className="size-2.5" />
                  {d('实时动态码', 'Live 2FA')}
                </Badge>
              </span>
              <span className="font-mono text-[11px] text-muted tabular-nums">
                {d('剩余 19 秒', '19s left')}
              </span>
            </div>
            <div className="flex items-center justify-between gap-3">
              <div className="flex items-center gap-3">
                <span className="font-mono text-[26px] font-bold tracking-[0.16em] text-foreground tabular-nums">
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

/** 5. Agent approval card when requesting a one-time TOTP code (`vibe vault totp GITHUB_LOGIN.totp`). */
export function TotpApprovalDialogBody({ protection = 'protected' }: { protection?: 'standard' | 'protected' }) {
  const { t } = useTranslation();
  const d = useDraft();
  return (
    <div className="flex min-w-0 flex-col gap-4">
      {/* Header summary */}
      <div className="flex flex-col gap-2 rounded-xl border border-edge bg-surface-2 p-3.5">
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant="info">
            <Clock className="size-3" />
            {d('一次性 2FA 验证码', 'One-time 2FA code')}
          </Badge>
          <Badge variant={protection === 'protected' ? 'warning' : 'secondary'}>
            {protection === 'protected' ? t('vaults.protected') : t('vaults.standard')}
          </Badge>
        </div>

        <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1.5 text-xs">
          <dt className="text-muted">{d('请求会话', 'Session')}</dt>
          <dd className="truncate font-medium text-foreground">{d('自动登录 GitHub 配置 Webhook', 'Log in to GitHub for webhook setup')}</dd>
          <dt className="text-muted">{d('目标字段', 'Field')}</dt>
          <dd className="font-mono font-semibold text-foreground">GITHUB_LOGIN.totp</dd>
          <dt className="text-muted">{d('调用命令', 'Command')}</dt>
          <dd className="truncate font-mono text-foreground">vibe vault totp GITHUB_LOGIN.totp</dd>
          <dt className="text-muted">{d('用途说明', 'Reason')}</dt>
          <dd className="text-foreground">{d('在浏览器中填写两步验证 6 位动态码', 'Enter 6-digit 2FA code in browser login')}</dd>
        </dl>
      </div>

      <Notice tone="success" icon={ShieldCheck}>
        {d(
          '批准后仅向该会话返回 1 个 30 秒有效的 6 位动态码，原始 2FA 密钥不会暴露给 Agent。',
          'Returns only one 6-digit code valid for 30 seconds. The underlying 2FA seed is never exposed to the agent.',
        )}
      </Notice>

      {/* Grant duration defaulting to one-time */}
      <div className="flex flex-col gap-1.5">
        <div className="flex items-center justify-between gap-2">
          <span className="text-[13px] font-medium text-foreground">{d('授权时长', 'Duration')}</span>
          <span className="text-xs text-muted">{d('2FA 默认仅批准本次取码', 'Defaults to a single code for 2FA')}</span>
        </div>
        <SegmentedRadio
          value="one-time"
          ariaLabel={d('授权时长', 'Duration')}
          onChange={noop}
          options={[
            { id: 'one-time', label: d('仅这一次', 'One time') },
            { id: '300', label: d('5 分钟', '5 min') },
            { id: '1800', label: d('30 分钟', '30 min') },
          ]}
        />
      </div>

      <div className="flex flex-wrap items-center justify-end gap-2 border-t border-border pt-3">
        <Button type="button" variant="ghost">{d('拒绝', 'Deny')}</Button>
        <Button type="button">
          {protection === 'protected' ? <ShieldCheck className="size-4" /> : <Clock className="size-4" />}
          {protection === 'protected'
            ? d('用 Passkey 批准并签发动态码', 'Approve with Passkey & issue code')
            : d('批准并签发动态码', 'Approve & issue code')}
        </Button>
      </div>
    </div>
  );
}
