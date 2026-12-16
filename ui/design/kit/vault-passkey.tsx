// Proposal: reset and change the Vault's Passkey (ui/design: vault/passkey/*). The Vault's settings
// dialog gains a 通行密钥 section; reset (nothing Protected) and change (old Passkey in hand) run inside
// the same dialog, and every Passkey tap happens on sandbox.avibe.bot, whose card shows signed facts only.
// Flat sections divided by hairlines, no card inside the dialog. Draft zh copy inline. Props only.
import clsx from 'clsx';
import { Check, Fingerprint, KeyRound, Loader2, Lock, ShieldCheck } from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import { SegmentedRadio } from '@/components/ui/segmented';
import { Switch } from '@/components/ui/switch';

const noop = () => {};

export type PasskeyState =
  | { kind: 'none' }
  | { kind: 'set'; protectedCount: number; legacy?: boolean }
  | { kind: 'member'; protectedCount: number };

/** What the 通行密钥 row adds after an action or an exit. */
export type RowNote = 'reset' | 'changed' | 'interrupted' | 'interrupted-created';

// ── The dialog shell ─────────────────────────────────────────────────────────

function Shell({ children, title }: { children: React.ReactNode; title: string }) {
  return (
    <Dialog open>
      <DialogContent className="max-w-md gap-0 p-0" closeLabel="关闭">
        <DialogTitle className="sr-only">{title}</DialogTitle>
        {children}
      </DialogContent>
    </Dialog>
  );
}

function Head({ icon: Icon = ShieldCheck, title, sub, step }: { icon?: typeof ShieldCheck; title: string; sub?: string; step?: string }) {
  return (
    <div className="flex flex-col gap-3 px-6 pb-4 pt-6 max-md:px-5 max-md:pt-4">
      <div className="flex items-start gap-3 pr-6">
        <span className="flex size-10 shrink-0 items-center justify-center rounded-xl bg-mint-soft text-mint-ink shadow-decor-sm-mint">
          <Icon className="size-5" />
        </span>
        <div className="flex flex-col gap-0.5">
          <span className="text-passkey-title font-semibold text-foreground">{title}</span>
          {sub && <span className="text-xs text-muted">{sub}</span>}
        </div>
      </div>
      {step && <span className="text-xs font-medium text-muted">{step}</span>}
    </div>
  );
}

const Section = ({ children, className }: { children: React.ReactNode; className?: string }) => (
  <div className={clsx('border-t border-border px-6 py-4 max-md:px-5', className)}>{children}</div>
);

const Facts = ({ lines }: { lines: string[] }) => (
  <ul className="flex flex-col gap-2.5">
    {lines.map((line) => (
      <li key={line} className="flex items-start gap-2.5 text-passkey-body leading-relaxed text-foreground">
        <span aria-hidden className="mt-2 size-1.5 shrink-0 rounded-full bg-mint" />
        {line}
      </li>
    ))}
  </ul>
);

function Foot({ children }: { children: React.ReactNode }) {
  return <div className="flex justify-end gap-2 border-t border-border px-6 py-4 max-md:px-5 max-md:pb-6 [&>button]:max-md:h-11 [&>button]:max-md:flex-1">{children}</div>;
}

// ── 1. Settings ──────────────────────────────────────────────────────────────

function PasskeyRow({ state, note }: { state: PasskeyState; note?: RowNote }) {
  const set = state.kind !== 'none';
  const count = state.kind === 'none' ? 0 : state.protectedCount;
  const status = !set ? '还没有设置' : count > 0 ? `已设置 · 保护着 ${count} 个条目` : '已设置 · 没有保护档条目';
  const action = state.kind === 'set' ? (count > 0 ? '更换' : '重置') : null;
  return (
    <Section>
      <div className="flex items-center gap-3">
        <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-field text-mint-ink">
          <KeyRound className="size-4" />
        </span>
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className="flex items-center gap-2 text-passkey-body font-semibold text-foreground">
            通行密钥
            {note === 'reset' && <Badge variant="success" className="px-1.5 py-0 text-2xs"><Check className="size-2.5" />已重置</Badge>}
            {note === 'changed' && <Badge variant="success" className="px-1.5 py-0 text-2xs"><Check className="size-2.5" />已更换</Badge>}
          </span>
          <span className="text-xs text-muted">{status}</span>
        </div>
        {action && <Button variant="outline" size="sm" className="shrink-0 max-md:h-10">{action}</Button>}
      </div>
      <div className="mt-2 flex flex-col gap-1 pl-12 text-xs leading-relaxed">
        {!set && <span className="text-muted">第一次把条目改为保护档时设置。</span>}
        {state.kind === 'member' && <span className="text-muted">只有所有者能更换或重置。</span>}
        {note === 'changed' && <span className="text-mint-ink">旧通行密钥已停用，可以从密码管理器里删掉。</span>}
        {(note === 'interrupted' || note === 'interrupted-created') && <span className="text-mint-ink">上次更换没有完成，旧通行密钥照常能用。</span>}
        {note === 'interrupted-created' && <span className="text-muted">那次新建的通行密钥没有用上，可以删掉。</span>}
        {state.kind === 'set' && <span className="w-fit cursor-pointer font-medium text-cyan-ink hover:underline">通行密钥丢了？</span>}
      </div>
    </Section>
  );
}

export function PasskeySettings({ state, note }: { state: PasskeyState; note?: RowNote }) {
  return (
    <Shell title="保护档设置">
      <Head title="保护档设置" sub="保险库保持解锁的时长、授权的严格程度和通行密钥。" />
      <Section>
        <div className="flex flex-col gap-1.5">
          <span className="text-passkey-body font-medium text-foreground">解锁窗口</span>
          <SegmentedRadio<'300' | '600' | '1800'>
            value="600"
            onChange={noop}
            ariaLabel="解锁窗口"
            options={[
              { id: '300', label: '5 分钟' },
              { id: '600', label: '10 分钟' },
              { id: '1800', label: '30 分钟' },
            ]}
          />
          <span className="text-passkey-meta text-muted">解锁后保险库在此浏览器中保持解锁的时长。下次解锁时生效。</span>
        </div>
      </Section>
      <Section>
        <div className="flex items-start gap-3">
          <div className="flex min-w-0 flex-1 flex-col gap-1">
            <span className="text-passkey-body font-semibold text-foreground">严格授权</span>
            <span className="text-passkey-note leading-snug text-muted">每次授权和查看都要求通行密钥，而不仅是沙箱内确认。</span>
          </div>
          <Switch checked={false} onCheckedChange={noop} label="严格授权" />
        </div>
      </Section>
      <PasskeyRow state={state} note={note} />
      <div className="h-2" />
    </Shell>
  );
}

// ── 2. Reset ─────────────────────────────────────────────────────────────────

export function ResetConfirm() {
  return (
    <Shell title="重置通行密钥">
      <Head icon={KeyRound} title="重置通行密钥" sub="保险库里没有保护档条目，所以可以重置。" />
      <Section>
        <Facts
          lines={[
            '下次把条目改为保护档时，设置新的通行密钥。',
            '旧通行密钥还留在浏览器或密码管理器里，可以自己删掉。',
            '标准档条目照常使用；查看它的值、关闭「每次询问」时，会先请你设置新的通行密钥。',
          ]}
        />
      </Section>
      <Foot>
        <Button variant="ghost">取消</Button>
        <Button variant="default">重置</Button>
      </Foot>
    </Shell>
  );
}

// ── 3. Change ────────────────────────────────────────────────────────────────

export function ChangeIntro({ protectedCount }: { protectedCount: number }) {
  return (
    <Shell title="更换通行密钥">
      <Head icon={KeyRound} title="更换通行密钥" sub={`${protectedCount} 个保护档条目原样不变。`} step="第 1 步，共 2 步" />
      <Section>
        <Facts
          lines={[
            '先用旧通行密钥确认，再创建新的。',
            '新的试开一次成功后，旧的才停用；在那之前旧的照常能用。',
          ]}
        />
      </Section>
      <Foot>
        <Button variant="ghost">取消</Button>
        <Button variant="default" className="gap-1.5"><Fingerprint className="size-4" />用旧通行密钥确认</Button>
      </Foot>
    </Shell>
  );
}

export function ChangeVerify() {
  return (
    <Shell title="更换通行密钥">
      <Head icon={KeyRound} title="更换通行密钥" sub="新通行密钥已创建。" step="第 2 步，共 2 步" />
      <Section>
        <Facts lines={['用新通行密钥试开一次保险库。', '试开成功才换过去；现在旧通行密钥还在用。']} />
      </Section>
      <Foot>
        <Button variant="ghost">取消</Button>
        <Button variant="default" className="gap-1.5"><Fingerprint className="size-4" />用新通行密钥试开</Button>
      </Foot>
    </Shell>
  );
}

export function ChangeConfirming() {
  return (
    <Shell title="更换通行密钥">
      <Head icon={KeyRound} title="更换通行密钥" step="第 2 步，共 2 步" />
      <Section>
        <div role="status" className="flex items-center gap-2.5 text-passkey-body text-foreground">
          <Loader2 className="size-4 animate-spin text-mint-ink" />
          正在确认结果…
        </div>
      </Section>
      <div className="h-2" />
    </Shell>
  );
}

// ── 4. Lost ──────────────────────────────────────────────────────────────────

export function Lost({ protectedCount }: { protectedCount: number }) {
  const none = protectedCount === 0;
  return (
    <Shell title="通行密钥丢了">
      <Head icon={KeyRound} title="通行密钥丢了" />
      <Section>
        <Facts
          lines={
            none
              ? ['保险库里没有保护档条目，可以直接重置，下次再设置新的。']
              : [
                  `${protectedCount} 个保护档条目只能用这个通行密钥打开，也只能用它更换。`,
                  '它若同步在 iCloud 钥匙串或密码管理器里，同步了的设备上还能用。',
                  '标准档条目不受影响。',
                ]
          }
        />
      </Section>
      <Foot>
        {none ? (
          <>
            <Button variant="ghost">取消</Button>
            <Button variant="default">重置通行密钥</Button>
          </>
        ) : (
          <Button variant="outline">知道了</Button>
        )}
      </Foot>
    </Shell>
  );
}

// ── sandbox.avibe.bot: signed facts only ──────────────────────────────────────────

export function SandboxCard({ title, step, host, facts, button, phone = false }: {
  title: string;
  step: string;
  host: string;
  facts: { label: string; value: string }[];
  button: string;
  phone?: boolean;
}) {
  return (
    <div className="flex h-full w-full flex-col bg-canvas text-foreground">
      <div className="flex items-center justify-center gap-1.5 border-b border-edge bg-surface px-4 py-2.5 text-xs text-muted">
        <Lock className="size-3.5 text-mint-ink" />
        <span className="font-mono font-medium text-foreground">sandbox.avibe.bot</span>
      </div>
      <div className="flex flex-1 items-center justify-center p-5">
        <div className={clsx('w-full rounded-2xl border border-edge bg-surface p-6 shadow-elevation-2', phone ? 'max-w-xs' : 'max-w-sm')}>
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
      </div>
    </div>
  );
}

/** The way in from where a lost Passkey is noticed: under the Protected unlock panel, the same answer. */
export function LostLinkUnder({ children }: { children: React.ReactNode }) {
  return (
    <div className="flex flex-col items-center">
      <div className="w-full">{children}</div>
      <span className="mt-10 w-fit cursor-pointer text-passkey-body font-medium text-cyan-ink hover:underline">通行密钥丢了？</span>
    </div>
  );
}
