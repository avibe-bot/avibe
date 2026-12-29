// The security window (sandbox.avibe.bot, a 520 × 760 popup on a desktop and a full screen on a phone) for a
// second passkey, for changing one, and for opening with the other when one has changed (approved 2026-12-29, not shipped;
// ui/design: vault/two-passkeys-window/*). Its owner is the vault-sandbox repository; these are drawn here,
// as vault/passkey/change-tap* are, so the whole way can be read in one place.
//
// One window carries all three steps. 添加第二把 and 更换 open it directly, so what used to stand in an
// Avibe dialog before it is said here, above the first button. Between steps 2 and 3 the window reloads
// itself (the `preparing` state) and asks for nothing. Every system prompt needs a press inside this window.
import type { ReactNode } from 'react';
import { ChevronDown, Fingerprint, Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';

import {
  APPLE_PASSWORDS,
  vaultKeyInText,
  vaultKeyItself,
  vaultKeyName,
  vaultKeyShort,
  vaultKeyTakes,
  type VaultKey,
} from './vault-keys';
import { SandboxScreen } from './vault-passkey';

/** Where the window came from: a synthetic instance. */
const HOST = 'demo-app.avibe.bot';

type Action = { label: string; icon?: boolean };

function KeyWindow({
  title,
  step,
  subject = HOST,
  children,
  error,
  aside,
  cancel = '取消',
  action,
  links = [],
  hint,
  busy,
}: {
  title: ReactNode;
  step?: 1 | 2 | 3;
  /** The line under the title: whose vault this is, or which secret is being opened. */
  subject?: string;
  children?: ReactNode;
  /** Why the last press did not count. The step stays as it was, so it can be pressed again. */
  error?: string;
  /** What that press may have left behind, under the reason. */
  aside?: string;
  cancel?: string | null;
  action?: Action;
  /** The other ways on, as text under the buttons; `hint` is what to know before the first of them. */
  links?: string[];
  hint?: string;
  /** Work the window does by itself: no buttons. */
  busy?: string;
}) {
  return (
    <SandboxScreen>
      <div className="w-full max-w-sm rounded-2xl border border-edge bg-surface p-6 shadow-elevation-2">
        {step ? <span className="text-xs font-medium text-muted">第 {step} 步，共 3 步</span> : null}
        <h1 className="mt-1 text-balance text-lg font-semibold leading-snug tracking-tight">{title}</h1>
        <p className="mt-1 break-all text-xs text-muted">{subject}</p>
        <div className="mt-4 flex flex-col gap-3 border-t border-border pt-4 text-sm leading-relaxed">
          {busy ? (
            <span role="status" className="flex items-center gap-2.5">
              <Loader2 className="size-4 shrink-0 animate-spin text-mint-ink" />
              {busy}
            </span>
          ) : children}
        </div>
        {error ? (
          <p
            role="alert"
            className="mt-4 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2.5 text-passkey-body leading-relaxed text-destructive-ink"
          >
            {error}
          </p>
        ) : null}
        {aside ? <p className="mt-2.5 text-passkey-body leading-relaxed text-muted">{aside}</p> : null}
        {action && !busy ? (
          <div className="mt-6 flex gap-2.5">
            {cancel ? <Button type="button" variant="outline" className="h-11 px-4">{cancel}</Button> : null}
            <Button type="button" className="h-11 min-w-0 flex-1 px-3">
              {action.icon === false ? null : <Fingerprint />}
              {action.label}
            </Button>
          </div>
        ) : null}
        {links.length ? (
          <div className="mt-3 flex flex-col">
            {hint ? <p className="mt-2 text-xs leading-relaxed text-muted">{hint}</p> : null}
            {links.map((link) => (
              <button
                key={link}
                type="button"
                className="flex min-h-10 w-full cursor-pointer items-center justify-center text-passkey-body font-medium text-cyan-ink hover:underline"
              >
                {link}
              </button>
            ))}
          </div>
        ) : null}
      </div>
    </SandboxScreen>
  );
}

/** For someone without 1Password, closed until asked for. */
function OtherPlaces({ open }: { open?: boolean }) {
  return (
    <details open={open} className="group text-passkey-body">
      <summary className="flex min-h-8 cursor-pointer list-none items-center gap-1 text-muted hover:text-foreground [&::-webkit-details-marker]:hidden">
        没有 1Password，还能存到哪里？
        <ChevronDown className="size-3.5 shrink-0 group-open:rotate-180" />
      </summary>
      <ul className="mt-1.5 flex flex-col gap-1.5 rounded-lg bg-field px-3 py-2.5">
        <li><span className="font-medium">硬件安全密钥</span>（目前只能在 Chrome 里用）</li>
        <li><span className="font-medium">别的密码管理器也能试</span>，不行会当场告诉你，原来的不受影响。</li>
      </ul>
    </details>
  );
}

/** Where a new one may go, in one line, given where the passkey that stays is. iOS puts 苹果「密码」 first on its
 *  own card, so on a phone the line says how to leave it, before the card opens. */
function putElsewhere(stays: VaultKey, phone?: boolean): string {
  const taken = vaultKeyTakes(stays);
  if (taken === APPLE_PASSWORDS) {
    return phone
      ? '系统卡片若默认选了苹果「密码」，点「其他选项」改选 1Password。'
      : '请存到 1Password 等分开的地方，不要存进苹果「密码」。';
  }
  return taken ? `请存到苹果「密码」等分开的地方，不要存进${taken.trimEnd()}。` : '请存到与现有钥匙分开的地方。';
}

/** A second passkey, step 1: say what will happen, and confirm with the one there is. */
export function AddConfirmWindow({ first, placesOpen }: { first: VaultKey; placesOpen?: boolean }) {
  const taken = vaultKeyTakes(first);
  const apple = taken === APPLE_PASSWORDS;
  return (
    <KeyWindow step={1} title="添加第二把通行密钥" action={{ label: '用现有通行密钥确认' }}>
      <p>先用现有的通行密钥确认，再在另一个位置创建第二把。现有的条目不受影响。</p>
      <p>
        {taken
          ? `请存到${apple ? ' 1Password ' : APPLE_PASSWORDS}等与现有钥匙分开的地方；两把都在${taken}里不算备份。`
          : '请存到与现有钥匙分开的地方；两把在同一个位置不算备份。'}
      </p>
      {apple ? <OtherPlaces open={placesOpen} /> : null}
    </KeyWindow>
  );
}

/** A refused passkey may still lie in the store that made it: the browser creates it before Avibe can read where
 *  it went. It then stands beside the one that opens the vault, under a name that does not tell them apart, and
 *  deleting the wrong one loses everything. So no refusal, and no other line on these pages, says that a passkey
 *  can be deleted; this one says to leave both. */
const leftBehind = (place: string) => `${place.trimStart()}里会多出今天建的这把，留着不碍事。先别去删，免得删错原来那把。`;

/** Which passkey stays, in the words of the flow: 「第一把」 when adding, 「另一把」 when changing. */
type Kept = '第一把' | '另一把';

/** Why a passkey just made is not taken: the reason, what it left behind, how to find out, and the way on. */
type Refusal = { error?: string; aside?: string; look?: string; goOn?: string };

/** Beside a passkey whose place was never recorded, a new one in Apple Passwords may or may not be a second
 *  place, and only its owner knows. So it stops here and says why, and `goOn` takes his word for it: it goes on
 *  to step 3 with the passkey just made, and creates no other. `look` is how he finds out: the one just made is
 *  in that list too, so finding one says nothing and finding more than one does. Another Avibe's passkey would
 *  be found as well, which errs towards saving elsewhere. */
const unrecorded = (kept: Kept) => ({
  error: `${kept}存在哪里没有记录，它可能也在${APPLE_PASSWORDS}里，所以这把没有加到保险库里。请把这把存到别的地方。`,
  aside: leftBehind(APPLE_PASSWORDS),
  look: `拿不准就打开「密码」搜 avibe-vault：不止一把，${kept}多半就在里面。`,
  goOn: `${kept}不在${APPLE_PASSWORDS}里，就存这里`,
});

/** The other way round: the new one's store did not say who it is, or named itself in a way Avibe does not know
 *  (Apple Passwords does on some devices). A doubt is never taken for a second place, so it stops here too; `goOn`
 *  goes on with the passkey just made. Looking into Apple's list helps only while the one that stays may be there. */
const unrecognised = (kept: Kept, stays: VaultKey) => ({
  error: `认不出这把存在哪里，它可能和${kept}在同一个位置，所以没有加到保险库里。请把这把存到别的地方。`,
  aside: leftBehind('那个位置'),
  look: stays.place && stays.place !== APPLE_PASSWORDS
    ? undefined
    : `拿不准就打开「密码」搜 avibe-vault：不止一把，这把和${kept}多半都在里面。`,
  goOn: `它和${kept}不在同一个位置，就存这里`,
});

/** The new one went where the passkey that stays is. Avibe can know that much without knowing the store's name. */
const samePlace = (kept: Kept, place: string | null) => (place
  ? {
      error: `这把也存在${place}里，和${kept}是同一个位置，没有加到保险库里。请选别的位置再试一次。`,
      aside: leftBehind(place),
    }
  : {
      error: `这把和${kept}存在同一个位置，没有加到保险库里。请选别的位置再试一次。`,
      aside: leftBehind('那个位置'),
    });

/** The store itself refused, before making anything: it holds the passkey that stays or, on a second try, the
 *  one just refused. Avibe is not told which, nor which store it was, so the sentence claims neither. */
const HELD = { error: '这个位置已经有一把了，没有再建。请选别的位置再试一次。' };

/** Step 2: create it somewhere else. */
export function AddCreateWindow({
  first,
  phone,
  placesOpen,
  refused,
}: {
  first: VaultKey;
  phone?: boolean;
  placesOpen?: boolean;
  refused?: 'same-place' | 'unsupported' | 'unrecorded' | 'unrecognised' | 'held';
}) {
  const taken = vaultKeyTakes(first);
  const refusal: Record<NonNullable<typeof refused>, Refusal> = {
    'same-place': samePlace('第一把', first.place ? taken : null),
    unsupported: {
      error: '存在这个位置的通行密钥打不开保护档，没有加到保险库里。请选别的位置再试一次。',
      aside: leftBehind('那个位置'),
    },
    unrecorded: unrecorded('第一把'),
    unrecognised: unrecognised('第一把', first),
    held: HELD,
  };
  const { error, aside, look, goOn }: Refusal = refused ? refusal[refused] : {};
  return (
    <KeyWindow
      step={2}
      title="在另一个位置创建第二把"
      error={error}
      aside={aside}
      action={{ label: '创建第二把通行密钥' }}
      links={goOn ? [goOn] : undefined}
      hint={look}
    >
      <p>{putElsewhere(first, phone)}</p>
      {taken === APPLE_PASSWORDS ? <OtherPlaces open={placesOpen} /> : null}
    </KeyWindow>
  );
}

/** Five minutes from the first confirmation, for all tries together. Then the window can do nothing more.
 *  `unchanged` is said only when the Avibe itself has answered that nothing changed; with no answer the window
 *  claims nothing (`unknown`) and says what the shipped change dialog says then (`changeDialog.confirmingUncertain`),
 *  where he can check again. `made`: this round created a passkey, which now lies beside the one in use. */
export function TimeOverWindow({ outcome, flow }: { outcome: 'unchanged' | 'unchanged-made' | 'unknown'; flow: '添加' | '更换' }) {
  const action = { label: '关闭', icon: false };
  if (outcome === 'unknown') {
    return (
      <KeyWindow title="时间到了" cancel={null} action={action}>
        <p>暂时无法确认{flow}结果。请先保留新旧两个通行密钥，稍后重新确认。</p>
      </KeyWindow>
    );
  }
  return (
    <KeyWindow title="时间到了，保险库没有改动" cancel={null} action={action}>
      <p>这几步要在 5 分钟内做完。现有的通行密钥照常能用，关掉这个窗口再从头来一次就好。</p>
      {outcome === 'unchanged-made' ? <p>今天建的那把没有用上，留着不碍事，先别去删。</p> : null}
    </KeyWindow>
  );
}

/** Between steps 2 and 3 the window reloads into an empty sandbox: a moment, and nothing to press. */
export function PreparingWindow() {
  return <KeyWindow step={3} title="用新通行密钥试开" busy="正在准备试开…" />;
}

/** Step 3 of adding: the new one has to open the vault once, from nothing, before it counts. */
export function AddTryWindow({ place, failed }: { place: string | null; failed?: boolean }) {
  return (
    <KeyWindow
      step={3}
      title="用新通行密钥试开"
      error={failed ? '这一次没能打开，现有设置没有改动。可以再试一次。' : undefined}
      action={{ label: '用新通行密钥试开' }}
    >
      <p>
        试开一次确认这把新钥匙{place ? `（${place}）` : ''}真能打开。试开通过后两把同时可用；没通过不会改动现有设置。
      </p>
    </KeyWindow>
  );
}

/** 更换, step 1. With two, the other one confirms and the one being changed is never asked for. The last
 *  sentence, about an old backup, is said here and nowhere else. */
export function ReplaceConfirmWindow({ old, other }: { old: VaultKey; other: VaultKey | null }) {
  const { i18n } = useTranslation();
  const short = other ? vaultKeyShort(other, i18n.language, old) : null;
  return (
    <KeyWindow step={1} title="更换通行密钥" action={{ label: short ? `用${short}确认` : '用现有通行密钥确认' }}>
      <p className="font-medium">将换掉{vaultKeyItself(old, i18n.language, other)}，保护档会重新加密。</p>
      <p>
        先用{short ? `另一把（${short.trim()}）` : '它'}确认，再创建新的；新的试开成功后，旧的立刻停用，中途取消不会改动现有保险库。
      </p>
      <p>换完后旧通行密钥再也打不开现在的保险库；但更早的备份抹不掉，谁拿到旧备份和旧通行密钥，里面的内容他仍能打开。</p>
    </KeyWindow>
  );
}

/** 更换, step 2: a new one, or, with another passkey still in hand, the old one ended now without it. */
export function ReplaceCreateWindow({ other, refused, phone }: {
  other: VaultKey | null;
  refused?: 'same-place' | 'unrecorded' | 'unrecognised' | 'held';
  phone?: boolean;
}) {
  const taken = other ? vaultKeyTakes(other) : null;
  const refusal: Record<NonNullable<typeof refused>, Refusal> = {
    'same-place': samePlace('另一把', other?.place ? taken : null),
    unrecorded: unrecorded('另一把'),
    unrecognised: other ? unrecognised('另一把', other) : {},
    held: HELD,
  };
  const { error, aside, look, goOn }: Refusal = refused ? refusal[refused] : {};
  let where = '可以和旧的存在同一个位置，也可以换个地方。';
  if (other) where = taken && taken !== APPLE_PASSWORDS ? `请保存到与${taken}分开的地方。` : putElsewhere(other, phone);
  return (
    <KeyWindow
      step={2}
      title="创建新的通行密钥"
      error={error}
      aside={aside}
      action={{ label: '创建新的通行密钥' }}
      hint={look}
      links={[...(goOn ? [goOn] : []), ...(other ? ['手边没有新的，先让旧的作废'] : [])]}
    >
      <p>{where}</p>
    </KeyWindow>
  );
}

/** 更换, step 2, the other way: end the old one now. It takes effect on this press; one passkey is left. */
export function RevokeWindow({ old, other }: { old: VaultKey; other: VaultKey }) {
  const { i18n } = useTranslation();
  return (
    <KeyWindow title="先让旧的作废" cancel="返回" action={{ label: '确认作废旧钥匙', icon: false }}>
      <p className="font-medium">确认后保护档会重新加密，{vaultKeyItself(old, i18n.language, other)}立刻作废。</p>
      <p>
        之后只剩{vaultKeyInText(other, i18n.language, old)}这一把，建议尽快再加一把作备份。
      </p>
    </KeyWindow>
  );
}

/** 更换, step 3. */
export function ReplaceTryWindow() {
  return (
    <KeyWindow step={3} title="用新通行密钥试开" action={{ label: '用新通行密钥试开' }}>
      <p>试开一次确认新钥匙能打开；通过后保护档会重新加密，旧的立刻停用。</p>
    </KeyWindow>
  );
}

/** The re-encryption itself, all of it or none of it. */
export function ReencryptingWindow() {
  return <KeyWindow title="更换通行密钥" busy="正在重新加密保护档，请保持这个窗口打开。" />;
}

/** The approval this window asks for today, before anything goes wrong: shown as the way in, not proposed. */
export function ApproveWindow({ secretName, session, command }: { secretName: string; session: string; command: string }) {
  const facts = [['会话', session], ['命令', command], ['密钥', secretName]] as const;
  return (
    <KeyWindow title="批准保护档访问" subject="1 个保护档项目" action={{ label: '确认批准' }}>
      <dl className="flex flex-col gap-2.5">
        {facts.map(([label, value]) => (
          <div key={label} className="flex flex-col gap-0.5">
            <dt className="text-xs text-muted">{label}</dt>
            <dd className={label === '会话' ? 'text-passkey-body' : 'break-all font-mono text-xs leading-relaxed'}>{value}</dd>
          </div>
        ))}
      </dl>
    </KeyWindow>
  );
}

/** The passkey was right and what it gave had changed: the other one finishes the same approval or reveal,
 *  here and now. Only the other one is asked for. */
export function OpenWithOtherWindow({
  failed,
  other,
  secretName,
}: {
  failed: VaultKey;
  other: VaultKey;
  secretName: string;
}) {
  const { i18n } = useTranslation();
  return (
    <KeyWindow
      // A name breaks as a whole: 「通行密钥」 is one word, and Chinese has no spaces to break it at.
      title={<><span className="inline-block">{vaultKeyName(failed, i18n.language, other)}</span>打不开保护档了</>}
      subject={secretName}
      action={{ label: `改用${vaultKeyShort(other, i18n.language, failed)}继续` }}
    >
      <p>验证通过了，但它打不开保护档了：它给的钥匙和原来不一样。条目都在，用另一把就能打开。</p>
    </KeyWindow>
  );
}

/** The end of the way: the other one gave a changed key too, or there is only the one. The entries are intact
 *  and a device that opened the vault before may still open them, so nothing is to be deleted meanwhile. */
export function NothingOpensWindow({ only, secretName }: { only?: boolean; secretName: string }) {
  return (
    <KeyWindow
      title={only ? '这把通行密钥打不开保护档了' : '两把通行密钥都打不开保护档'}
      subject={secretName}
      action={{ label: '再试一次' }}
    >
      <p>条目都还在。换一台以前用过的设备再试：它可能还打得开。</p>
      <p className="font-medium">先别删任何一把通行密钥。</p>
    </KeyWindow>
  );
}
