// The Protected vault with two independent passkeys, on Avibe's side (approved 2026-12-29, not shipped; ui/design:
// vault/two-passkeys/*): the line at the top of the Vaults page, the list of passkeys in 保护档设置, and
// the answer to 「通行密钥丢了？」. The security window they lead to is kit/vault-key-window.tsx.
//
// At most two. Each has one action, 「更换」: there is no 「移除」, since leaving a change half way (the
// security window's 「手边没有新的，先让旧的作废」) is the removal. Nothing here reminds on a timer; a
// passkey's own line says when it last opened the vault or was verified, and nothing more.
import { Check, KeyRound, Plus, TriangleAlert, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { DialogTitle } from '@/components/ui/dialog';
import {
  VaultPasskeyDialogFoot,
  VaultPasskeyDialogHead,
  VaultPasskeyFacts,
  VaultPasskeySection,
} from '@/components/ui/vault-passkey-views';
import { cn } from '@/lib/utils';

import { useDraft } from './draft';
import { keyFact, vaultKeyInText, vaultKeyName, type VaultKey } from './vault-keys';

/** What the line at the top of the Vaults page has to say. The passkeys are named from their own data. */
export type VaultKeyNoticeState =
  /** There is one passkey. Said once and closed for good: closing it is remembered for the person, on every
   *  device, and adding a second one ends it too. It covers and blocks nothing. */
  | { kind: 'one' }
  /** `failed` no longer opens the vault. Stands until it is changed. */
  | { kind: 'stopped'; failed: VaultKey; other: VaultKey }
  /** A Standard-tier check found that `failed` had changed, before it was needed. */
  | { kind: 'drifted'; failed: VaultKey; other: VaultKey };

export function VaultKeyNotice({ state }: { state: VaultKeyNoticeState }) {
  const { i18n } = useTranslation();
  const draft = useDraft();
  const language = i18n.language;
  const closable = state.kind === 'one';
  const tone = closable ? 'plain' : 'gold';
  const action = { one: draft('添加第二把', 'Add a second one'), stopped: '去更换', drifted: '去保护档设置' }[state.kind];
  let text: string;
  if (state.kind === 'one') {
    text = draft(
      '建议再加一把通行密钥作备份。万一现在这把用不了，还能打开保护档。',
      'We suggest a second passkey as a backup. If this one ever stops working, you can still open your Protected secrets.',
    );
  } else {
    const failed = `「${vaultKeyName(state.failed, language, state.other)}」`;
    const other = vaultKeyInText(state.other, language, state.failed);
    text = state.kind === 'stopped'
      ? `${failed}已打不开保护档，现在用${other}打开。`
      : `${failed}给的钥匙变了，它可能已经打不开保护档。建议现在用${other}试开并更换它。`;
  }
  const Icon = tone === 'gold' ? TriangleAlert : KeyRound;
  return (
    // The warm tint is the shipped setup panel's, which lies on a card. On the page it needs a surface of its
    // own under it, or the page's glow shows through and turns it brown.
    <div className={cn('rounded-xl bg-surface', closable && 'shadow-elevation-0')}>
      <div
        role={tone === 'gold' ? 'alert' : 'note'}
        className={cn(
          'flex items-start gap-2.5 rounded-xl border px-4 py-3 text-sm sm:items-center',
          tone === 'gold' ? 'border-gold/40 bg-gold/10' : 'border-edge',
        )}
      >
        <Icon className={cn('mt-0.5 size-4 shrink-0 sm:mt-0', tone === 'gold' ? 'text-gold-ink' : 'text-muted')} aria-hidden />
        <div className="flex min-w-0 flex-1 flex-col items-start gap-2.5 sm:flex-row sm:items-center sm:gap-4">
          <span className="min-w-0 leading-relaxed text-foreground sm:flex-1">{text}</span>
          <Button
            type="button"
            variant="outline"
            size="xs"
            className={cn('shrink-0 max-md:h-10 max-md:px-4', tone === 'gold' && 'border-gold/40 bg-surface')}
          >
            {action}
          </Button>
        </div>
        {closable ? (
          <Button type="button" variant="ghost" size="icon" className="-my-1 -mr-2 shrink-0 text-muted max-md:-mt-2" aria-label="关闭">
            <X className="size-4" />
          </Button>
        ) : null}
      </div>
    </div>
  );
}

const FAULT = { dead: '已失效', drifted: '可能已失效' } as const;

function KeyRow({ vaultKey, beside, badge }: { vaultKey: VaultKey; beside?: VaultKey; badge?: string }) {
  const { i18n } = useTranslation();
  const { fault } = vaultKey;
  return (
    <li className="flex flex-col gap-1.5 py-3">
      <div className="flex items-center gap-3">
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className="flex flex-wrap items-center gap-x-2 gap-y-1 text-passkey-body font-medium text-foreground">
            {vaultKeyName(vaultKey, i18n.language, beside)}
            {badge ? (
              <Badge variant="success" className="px-1.5 py-0 text-2xs">
                <Check className="size-2.5" />
                {badge}
              </Badge>
            ) : null}
            {fault ? <Badge variant="warning" className="px-1.5 py-0 text-2xs">{FAULT[fault.kind]}</Badge> : null}
          </span>
          <span className="text-xs text-muted">{keyFact(vaultKey, i18n.language)}</span>
        </div>
        <Button type="button" variant={fault ? 'default' : 'outline'} size="sm" className="shrink-0 max-md:h-10">
          更换
        </Button>
      </div>
      {vaultKey.place === null ? (
        <p className="text-xs leading-relaxed text-muted">
          它能正常打开保险库，但浏览器没告诉我们它存在哪里。两把都在苹果「密码」里不算备份，请自己确认它和第一把不在同一个位置。
        </p>
      ) : null}
    </li>
  );
}

/** What just happened, under the list: green for a result, muted for what is left to do about it. */
export interface VaultKeysNote {
  done?: string;
  aside?: string;
}

function KeysHead({ status }: { status: string }) {
  return (
    <div className="flex items-center gap-3">
      <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-field text-mint-ink">
        <KeyRound className="size-4" />
      </span>
      <div className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="text-passkey-body font-semibold text-foreground">通行密钥</span>
        <span className="text-xs text-muted">{status}</span>
      </div>
    </div>
  );
}

/** The same place for someone who manages the instance but does not own it: how many, and who may change
 *  them. The server sends such a reader no list, so no place and no date stands here. */
export function VaultKeysStatus({ keyCount, protectedCount }: { keyCount: number; protectedCount: number }) {
  return (
    <VaultPasskeySection className="-mt-2">
      <KeysHead status={`已设置 ${keyCount} 把 · 保护着 ${protectedCount} 个条目`} />
      <p className="mt-2 pl-12 text-xs leading-relaxed text-muted">只有所有者能添加或更换。</p>
    </VaultPasskeySection>
  );
}

/**
 * The 通行密钥 part of 保护档设置 for the vault's owner, in the place and shape it has today: the heading and
 * what it protects, then a row per passkey instead of the one button.
 */
export function VaultKeysSection({
  keys,
  protectedCount,
  badge,
  note,
  addLabel = '添加第二把',
}: {
  keys: VaultKey[];
  protectedCount: number;
  /** 「已添加」/「已更换」 beside the passkey it happened to. */
  badge?: { keyId: string; text: string };
  note?: VaultKeysNote;
  /** An older desktop app, which cannot run the security window, says 「在浏览器中添加」. */
  addLabel?: string;
}) {
  return (
    // The shipped view above ends with 8 px of its own.
    <VaultPasskeySection className="-mt-2">
      <KeysHead status={`保护着 ${protectedCount} 个条目`} />
      <div className="pl-12">
        <ul className="mt-3 flex flex-col divide-y divide-border border-t border-border">
          {keys.map((key) => (
            <KeyRow
              key={key.id}
              vaultKey={key}
              beside={keys.find((other) => other !== key)}
              badge={badge?.keyId === key.id ? badge.text : undefined}
            />
          ))}
        </ul>
        {note?.done || note?.aside ? (
          <div className="flex flex-col gap-1 pb-2 text-xs leading-relaxed">
            {note?.done ? <span className="text-mint-ink">{note.done}</span> : null}
            {note?.aside ? <span className="text-muted">{note.aside}</span> : null}
          </div>
        ) : null}
        <div className="flex flex-col items-start gap-1">
          {keys.length < 2 ? (
            <Button type="button" variant="outline" size="sm" className="mb-1.5 max-md:h-10">
              <Plus />
              {addLabel}
            </Button>
          ) : null}
          <button
            type="button"
            className="inline-flex w-fit cursor-pointer items-center text-left text-xs font-medium text-cyan-ink hover:underline max-md:min-h-10 max-md:py-1.5"
          >
            通行密钥丢了？
          </button>
        </div>
      </div>
    </VaultPasskeySection>
  );
}

/** 「通行密钥丢了？」 with two passkeys. `toSettings`: opened from the Protected unlock panel, so the way to
 *  the list is a button; opened from the list itself, closing it is already the way back. */
export function VaultKeyLostView({ toSettings }: { toSettings: boolean }) {
  return (
    <>
      <DialogTitle className="sr-only">通行密钥丢了</DialogTitle>
      <VaultPasskeyDialogHead icon={KeyRound} title="通行密钥丢了" />
      <VaultPasskeySection>
        <VaultPasskeyFacts
          lines={[
            '保护档条目由两把通行密钥保护，只要另一把还能用，条目就没有丢。',
            '回到设置，点丢了那一把旁边的「更换」，用还活着的那一把确认，就能换上新的，或先把丢掉的那把作废。',
            '如果两把都丢了，保护档条目无法找回；标准档条目不受影响。',
          ]}
        />
      </VaultPasskeySection>
      <VaultPasskeyDialogFoot>
        <Button type="button" variant={toSettings ? 'ghost' : 'outline'}>知道了</Button>
        {toSettings ? <Button type="button">去设置</Button> : null}
      </VaultPasskeyDialogFoot>
    </>
  );
}
