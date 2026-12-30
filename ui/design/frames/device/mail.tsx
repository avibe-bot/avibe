// SCRATCH (a new device), never merged. The mail about a device never seen before, as it arrives: in the
// shell every mail of avibe.bot has (its own colours, light whatever the reader's theme), around the facts
// this Avibe itself wrote. The mail belongs to avibe-bot-backend; this is its picture for the owner's look.
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import { deviceTime } from '@/components/devices/format';
import { datedTime, recordFrom, recordSeen, type NewDevice } from '@/components/devices/NewDevice';

export type MailCase = 'asks' | 'signedIn';

const INK = '#0a0a14';
const BODY = '#3a3e52';
const QUIET = '#9ba3b8';
const GREEN = '#047857';

export function mailSubject(kind: MailCase): string {
  return kind === 'asks' ? '一台新设备等你确认' : '一台新设备登录了你的 Avibe';
}

/** The reader around the mail: who sent it, its subject, when. Plain, and the reader's own theme. */
export function MailReader({ kind, at, children, onBack }: { kind: MailCase; at: string; children: ReactNode; onBack?: () => void }) {
  const { t, i18n } = useTranslation();
  return (
    <div data-mail={kind} className="flex min-h-screen flex-col bg-background text-foreground">
      <div className="border-b border-border px-4 py-3">
        {onBack && <button type="button" onClick={onBack} className="mb-2 font-mono text-[11px] text-muted hover:text-foreground">‹ 收件箱</button>}
        <div className="text-[15px] font-semibold leading-snug text-foreground">{mailSubject(kind)}</div>
        <div className="mt-1 flex items-baseline justify-between gap-3 text-[12px] text-muted">
          <span className="min-w-0 truncate">avibe.bot</span>
          <span className="shrink-0 tabular-nums">{deviceTime(at, t, i18n.language, 'stamp')}</span>
        </div>
        <div className="mt-0.5 text-[12px] text-muted">发给 max@example.test</div>
      </div>
      <div className="flex-1">{children}</div>
    </div>
  );
}

/** The mail itself. `onOpen`: the button, which leads to a page of his own Avibe. */
export function NewDeviceMail({ kind, device, host, onOpen }: { kind: MailCase; device: NewDevice; host: string; onOpen?: () => void }) {
  const { t, i18n } = useTranslation();
  const asks = kind === 'asks';
  const from = recordFrom(t, device.record);
  const seen = recordSeen(t, device.record);
  const rows: Array<[string, ReactNode]> = [
    [t('devices.guard.facts.device'), device.name],
    [t('devices.guard.facts.account'), device.account],
    // A mail is read on another day: the date, never 「今天」.
    [t('devices.guard.facts.time'), datedTime(t, i18n.language, device.record.at)],
    [t('devices.guard.facts.from'), (
      <>
        {from}
        {seen && <span style={{ display: 'block', color: QUIET, fontSize: 13 }}>{seen}</span>}
      </>
    )],
  ];
  // What follows the address is the engine's to decide.
  const link = `https://${host}/…`;
  return (
    <div style={{ background: '#f6f8fb', color: INK, fontFamily: "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif", padding: '32px 12px 28px' }}>
      <div style={{ textAlign: 'center', marginBottom: 22 }}>
        <span style={{ fontSize: 18, fontWeight: 600, letterSpacing: '-0.02em' }}>
          <span style={{ color: '#5bffa0', fontSize: 22, verticalAlign: -2 }}>●</span>&nbsp;avibe.bot
        </span>
        <div style={{ marginTop: 8, fontSize: 10, fontWeight: 600, letterSpacing: 1.6, color: GREEN, fontFamily: "'JetBrains Mono',ui-monospace,Menlo,monospace" }}>账号安全</div>
      </div>
      <div style={{ maxWidth: 600, margin: '0 auto', background: '#ffffff', border: '1px solid #dce6e2', borderRadius: 18, overflow: 'hidden', boxShadow: '0 18px 60px rgba(15,118,110,0.12)' }}>
        <div style={{ height: 3, background: 'linear-gradient(90deg,#5bffa0 0%,#3fe0e5 100%)' }} />
        <div style={{ padding: '32px 26px 28px' }}>
          <h1 style={{ margin: '0 0 6px', fontSize: 22, fontWeight: 600, lineHeight: 1.25, letterSpacing: '-0.02em' }}>{mailSubject(kind)}</h1>
          <div style={{ margin: '0 0 20px', color: '#5c6079', fontSize: 15, fontWeight: 500 }}>{host}</div>
          <table role="presentation" cellPadding={0} cellSpacing={0} style={{ width: '100%', margin: '0 0 18px', borderCollapse: 'collapse' }}>
            <tbody>
              {rows.map(([label, value]) => (
                <tr key={label}>
                  <td style={{ width: 56, padding: '5px 0', color: QUIET, fontSize: 14, verticalAlign: 'top' }}>{label}</td>
                  <td style={{ padding: '5px 0', color: INK, fontSize: 15, lineHeight: 1.5, wordBreak: 'break-word' }}>{value}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <p style={{ margin: '0 0 22px', color: BODY, fontSize: 15, lineHeight: 1.65 }}>
            {asks ? '它还没有进来，需要你确认。如果是你自己，请在常用的设备上点「是我」。' : '它已经可以打开你的 Avibe。如果是你自己，请忽略这封邮件。'}
          </p>
          <button type="button" data-mail-open="" onClick={onOpen} style={{ display: 'inline-block', padding: '14px 26px', border: 0, borderRadius: 10, background: GREEN, color: '#ffffff', fontSize: 15, fontWeight: 600, lineHeight: 1, cursor: 'pointer' }}>
            {asks ? '不是你？点这里拒绝它' : '不是你？点这里让它退出'}&nbsp;→
          </button>
          <p style={{ margin: '16px 0 0', color: QUIET, fontSize: 12, lineHeight: 1.6 }}>
            按钮无法使用？请将此链接粘贴到浏览器：<br />
            <span style={{ color: GREEN, wordBreak: 'break-all', textDecoration: 'underline' }}>{link}</span>
          </p>
          <hr style={{ margin: '26px 0 18px', border: 'none', borderTop: '1px solid #08081214' }} />
          <p style={{ margin: 0, color: QUIET, fontSize: 12, lineHeight: 1.65 }}>
            以上信息由你自己的 Avibe 记录，由 avibe.bot 代为发送。同一台设备只发送这一封。
          </p>
        </div>
      </div>
      <div style={{ maxWidth: 600, margin: '22px auto 0', padding: '0 12px', textAlign: 'center' }}>
        <p style={{ margin: '0 0 8px', color: '#5c6079', fontSize: 12, lineHeight: 1.65 }}>
          avibe.bot 负责登录你的 Avibe。<br />
          <span style={{ color: BODY }}>你的 Avibe 运行在你自己的机器或组织托管的虚拟机上。</span>
        </p>
        <p style={{ margin: 0, color: BODY, fontSize: 11, letterSpacing: 0.4 }}>© avibe.bot · 基于 Avibe 构建</p>
      </div>
    </div>
  );
}
