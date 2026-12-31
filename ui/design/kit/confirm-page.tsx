// PROPOSED 2027-01-01, not built · confirm.avibe.bot: the page where the owner confirms a new device with his
// passkey (ui/design: settings/new-device-passkey/confirm-*, make-*). It is a page of its own in a repository of
// its own, served by avibe.bot and never framed: no menu, no sign-in, no link that leads away. This kit mocks
// it with product tokens so its states and words can be reviewed; its copy is draft copy.
//
// What it must hold:
// - It is plainly Avibe's, and it shows large the one thing his touch signs: the address of the Avibe that asks.
// - Nothing on it leads to that address except the answer itself: a stranger's page could name its own. When
//   the request is over, the only way on is the browser's own way back.
// - It promises nothing about avibe.bot itself: it says who serves the page and who checks the answer.
import type { ReactNode } from 'react';
import { Fingerprint, Lock } from 'lucide-react';

import logo from '@/assets/logo.png';
import { Button } from '@/components/ui/button';

import { useDraft } from './draft';

/** The page, under the browser's own address field. The strip on top is NOT part of the page: it stands for the
 *  browser, so that a picture says where the page lives. The page itself paints no address of its own and no lock. */
export function ConfirmScreen({ children }: { children: ReactNode }) {
  return (
    <div className="relative flex h-full w-full flex-col bg-background text-foreground">
      <div data-browser-bar="" className="flex shrink-0 justify-center border-b border-edge bg-field px-4 py-2">
        <div className="flex w-full max-w-sm items-center justify-center gap-1.5 rounded-full bg-surface px-3 py-1.5 text-xs text-muted">
          <Lock className="size-3.5 text-muted" />
          <span className="font-medium text-foreground">confirm.avibe.bot</span>
        </div>
      </div>
      <div className="flex min-h-0 flex-1 items-center justify-center px-5 py-8">
        <div className="w-full max-w-md">{children}</div>
      </div>
    </div>
  );
}

/** Whose page this is. */
function Mark() {
  return (
    <div className="mb-6 flex items-center gap-2.5">
      <img src={logo} alt="" className="size-8 rounded-lg" />
      <span className="text-[15px] font-semibold tracking-tight text-foreground">Avibe</span>
    </div>
  );
}

/** The address his touch signs, large. A long name breaks before `.avibe.bot`, never inside a word while it fits. */
function Asks({ avibe }: { avibe: string }) {
  const at = avibe.indexOf('.');
  return (
    <div data-confirm-avibe="" className="mt-4 rounded-xl border border-edge bg-surface px-4 py-4 shadow-elevation-0">
      <div className="font-mono text-2xl font-semibold leading-tight text-foreground [overflow-wrap:anywhere] md:text-3xl">
        {at > 0 ? <>{avibe.slice(0, at)}<wbr />{avibe.slice(at)}</> : avibe}
      </div>
    </div>
  );
}

/** Who serves the page, said once and small. `checked`: where a confirmation can still be given, who checks it.
 *  Nothing more is promised: where a key is made, his Avibe takes what this page brings. */
function Foot({ checked = false }: { checked?: boolean }) {
  const t = useDraft();
  return (
    <p className="mt-6 text-[11px] leading-relaxed text-muted">
      {checked
        ? t('这一页由 avibe.bot 提供；确认结果由你自己的 Avibe 核对。', 'avibe.bot serves this page. Your own Avibe checks the result.')
        : t('这一页由 avibe.bot 提供。', 'avibe.bot serves this page.')}
    </p>
  );
}

export type ConfirmState =
  /** Asked, nothing pressed yet. */
  | 'ask'
  /** The touch was cancelled or did not pass: the same page, one line, and the button again. */
  | 'failed'
  /** The touch passed: the page is on its way back with the answer. */
  | 'returning'
  /** The two minutes are over. */
  | 'expired'
  /** Opened with nothing, or with something that is no Avibe's address. */
  | 'invalid';

/** `prove`: a new device waits and he confirms it. `make`: he makes the key, at the computer that runs Avibe. */
export function ConfirmPage({ avibe = 'max-app.avibe.bot', purpose = 'prove', state = 'ask' }: {
  avibe?: string;
  purpose?: 'prove' | 'make';
  state?: ConfirmState;
}) {
  const t = useDraft();
  const make = purpose === 'make';
  if (state === 'invalid') {
    return (
      <ConfirmScreen>
        <Mark />
        <h1 className="text-xl font-semibold text-foreground">{t('没有可以确认的 Avibe。', 'Nothing to confirm here.')}</h1>
        <p className="mt-2 text-[14px] leading-relaxed text-muted">{t('这一页要从你自己的 Avibe 打开。可以关掉它。', 'This page has to be opened from your own Avibe. You can close it.')}</p>
        <Foot />
      </ConfirmScreen>
    );
  }
  if (state === 'expired') {
    return (
      <ConfirmScreen>
        <Mark />
        <h1 className="text-xl font-semibold text-foreground">{t('这个请求已过期。', 'This request has expired.')}</h1>
        <p className="mt-2 text-[14px] leading-relaxed text-muted">{t('请回到上一页，重新开始。', 'Go back to the previous page and start again.')}</p>
        {/* The browser's own way back, nothing else: no button here leads to an address the page was given. */}
        <Button type="button" variant="secondary" className="mt-6 w-full">{t('返回上一页', 'Back')}</Button>
        <Foot />
      </ConfirmScreen>
    );
  }
  return (
    <ConfirmScreen>
      <Mark />
      <h1 className="text-xl font-semibold text-foreground">{make ? t('创建通行密钥', 'Create a passkey') : t('确认这台设备', 'Confirm this device')}</h1>
      <p className="mt-2 text-[14px] leading-relaxed text-muted">
        {make ? t('以后可以用它确认这个 Avibe 的新设备：', 'Later it can confirm new devices for this Avibe:') : t('确认后，它可以打开这个 Avibe：', 'Once confirmed, it can open this Avibe:')}
      </p>
      <Asks avibe={avibe} />
      {/* Confirming: he reads the address before he touches. Making: he comes from his own Settings at this very computer, and
          what he has to know now is where the key will live, for the system asks him that next. */}
      <p className="mt-3 text-[13px] leading-relaxed text-foreground">
        {make
          ? t('通行密钥保存在哪里，就随哪里同步：能进入你的 Apple 账号或 1Password 的人，也能用它确认。', 'A passkey syncs with wherever you keep it: whoever can get into your Apple account or your 1Password can confirm with it too.')
          : t('继续之前，请核对这是你自己的 Avibe。', 'Before you go on, check that this is your own Avibe.')}
      </p>
      {state === 'failed' && <p role="alert" className="mt-4 text-[12px] leading-relaxed text-gold-ink">{t('没有完成，请再试一次。', 'That did not work. Try again.')}</p>}
      {state === 'returning' ? (
        <p role="status" className="mt-6 flex h-11 items-center text-[13px] text-muted">{t(`正在回到 ${avibe}…`, `Going back to ${avibe}…`)}</p>
      ) : (
        <Button type="button" variant="brand" className="mt-6 h-11 w-full">
          <Fingerprint />
          {make ? t('创建通行密钥', 'Create a passkey') : t('用通行密钥确认', 'Confirm with passkey')}
        </Button>
      )}
      <Foot checked={!make} />
    </ConfirmScreen>
  );
}

/** STAGED, for a picture only: after the press the system asks for his face, finger or screen lock in a window of
 *  its own. Its words are the system's and are not drawn. */
export function SystemAsks({ children }: { children: ReactNode }) {
  const t = useDraft();
  return (
    <div className="relative h-full w-full">
      {children}
      <div className="absolute inset-0 bg-background/70 backdrop-blur-sm" />
      <div className="absolute inset-x-0 bottom-0 flex flex-col items-center gap-3 rounded-t-3xl border-t border-edge bg-popover px-6 pb-10 pt-6 text-center text-popover-foreground shadow-elevation-3-up">
        <span className="inline-flex items-center rounded-md bg-foreground px-2 py-1 text-[11px] font-medium leading-none text-background">{t('演示', 'Staged')}</span>
        <Fingerprint className="size-10 text-muted" />
        <div className="text-[15px] font-semibold text-foreground">{t('这里是系统自己的窗口', 'The system’s own window stands here')}</div>
        <p className="max-w-xs text-[13px] leading-relaxed text-muted">{t('面容、指纹或屏幕锁，由这台设备的系统来问。', 'Your face, your finger or the screen lock: the system of this device asks.')}</p>
      </div>
    </div>
  );
}
