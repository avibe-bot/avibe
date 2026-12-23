// A Bot's correspondent on another Avibe has a new mail key, or its address now leads to another Avibe
// (proposal). Avibe cannot tell a new computer from a new owner or an impostor, so the letters wait and the
// person is asked once, in the shape of a Vault request: a card at the end of that Bot's chat, and a row
// among the Inbox's pending requests. No Bot can answer it.
//   open     the question, what changed, how many letters wait, and the two answers at equal weight: the
//            card states what Avibe knows and does not lean towards either
//   kept     he said yes: one row, the record of it
//   blocked  he said no: the same row, with the one way back; nobody outside is told
// Rare ends of the open card: a correspondent that returns to a key it had already replaced cannot be
// confirmed, so only the no is offered; and when his answer could not be taken, one amber line says why,
// on the card he pressed (above the question when it changed under him, under it when to try later).
// MailCheckBar is the bar above the composer once an open card has moved out of sight: the Vault
// approval bar's shape, one per chat, counting the correspondents that wait.
import type { ReactNode } from 'react';
import { MailCheck, MailQuestionMark, MailX } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { buttonVariants } from '@/components/ui/button-variants';
import { VaultRequestSessionLink } from '@/components/ui/vault-request-session-link';
import { cn } from '@/lib/utils';

export type CheckState = 'open' | 'kept' | 'blocked';

/** Draft copy, the frame's to hold in both languages. */
export interface CheckCopy {
  title: string;
  /** What changed and what Avibe cannot tell, with the address in its place in the sentence. */
  body: (address: ReactNode) => ReactNode;
  /** How many letters wait for the answer; absent when none do. */
  waiting?: string;
  yes: string;
  no: string;
  /** The record after yes, and after no. */
  kept: string;
  blocked: string;
  /** The one way back after no. */
  allowAgain: string;
}

/** Why his answer was not taken: the question changed after it was shown, or it cannot be confirmed now. */
export interface CheckNotice {
  kind: 'changed' | 'later';
  text: string;
}

/** The Bot whose correspondent this is; the Inbox names it and links to its chat, where the card is. */
export interface CheckBot {
  sessionId: string;
  name: string;
}

const skins = {
  // The Vault request card of a chat (ui/design: vault/chat-requests/cards).
  chat: 'border-edge bg-surface px-3.5 py-3 shadow-elevation-0',
  // A row of the Inbox's pending requests (ui/design: inbox/approvals/*).
  inbox: 'border-gold/40 bg-gold/5 px-3.5 py-2.5 sm:px-4 sm:py-3',
};

const Address = ({ children }: { children: string }) => (
  <span className="break-all font-mono font-medium text-foreground">{children}</span>
);

export function MailCorrespondentCheck({
  state,
  address,
  copy,
  surface = 'chat',
  bot,
  canConfirm = true,
  notice,
}: {
  state: CheckState;
  address: string;
  copy: CheckCopy;
  surface?: 'chat' | 'inbox';
  bot?: CheckBot;
  /** False when the question cannot be answered with yes: only the no is offered. */
  canConfirm?: boolean;
  notice?: CheckNotice;
}) {
  const frame = cn('w-full rounded-xl border', skins[surface]);

  if (state !== 'open') {
    const Icon = state === 'kept' ? MailCheck : MailX;
    return (
      <div className={cn(frame, 'flex flex-col gap-1 sm:flex-row sm:items-center sm:gap-3')}>
        <div className="flex min-w-0 flex-1 items-start gap-3 sm:items-center">
          <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-wash text-muted">
            <Icon className="size-4" />
          </div>
          <div className="flex min-w-0 flex-1 flex-col gap-0.5">
            <span className="truncate font-mono text-sm font-semibold text-foreground">{address}</span>
            <span className="text-xs leading-relaxed text-muted">{state === 'kept' ? copy.kept : copy.blocked}</span>
          </div>
        </div>
        {state === 'blocked' ? (
          <Button variant="ghost" size="sm" className="-mr-1.5 shrink-0 self-end sm:mr-0 sm:self-center">
            {copy.allowAgain}
          </Button>
        ) : null}
      </div>
    );
  }

  return (
    <div className={cn(frame, 'flex flex-col gap-2.5')}>
      {notice?.kind === 'changed' ? <p className="text-xs font-medium text-gold-ink">{notice.text}</p> : null}
      <div className="flex items-center gap-3">
        <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-gold/15 text-gold-ink">
          <MailQuestionMark className="size-4" />
        </div>
        <span className="min-w-0 flex-1 text-sm font-semibold text-foreground">{copy.title}</span>
      </div>
      <p className="text-sm leading-relaxed text-secondary-foreground sm:pl-12">{copy.body(<Address>{address}</Address>)}</p>
      {notice?.kind === 'later' ? <p className="text-xs font-medium text-gold-ink sm:pl-12">{notice.text}</p> : null}
      <div className="flex flex-col gap-2.5 sm:flex-row sm:items-center sm:gap-4 sm:pl-12">
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-x-2 gap-y-1 text-sm text-foreground">
          {copy.waiting ? <span className="font-medium">{copy.waiting}</span> : null}
          {bot ? (
            <VaultRequestSessionLink
              session={{ id: bot.sessionId, label: bot.name, isWorkbench: true, isIdFallback: false }}
              className="text-xs"
            />
          ) : null}
        </div>
        <div className={cn('shrink-0 gap-2', canConfirm ? 'grid grid-cols-2 sm:flex' : 'flex justify-end')}>
          {canConfirm ? (
            <Button variant="secondary" size="sm">
              {copy.yes}
            </Button>
          ) : null}
          <Button variant="secondary" size="sm">
            {copy.no}
          </Button>
        </div>
      </div>
    </div>
  );
}

/** Above the composer, while an open card of this chat is out of sight; the whole bar leads to the card. */
export function MailCheckBar({ text, view }: { text: string; view: string }) {
  return (
    <div className="flex w-full items-center gap-2.5 rounded-xl border border-gold/40 bg-gold/10 px-3 py-2.5">
      <span className="flex size-7 shrink-0 items-center justify-center rounded-lg bg-gold/15 text-gold-ink">
        <MailQuestionMark className="size-4" />
      </span>
      <span className="min-w-0 flex-1 text-xs font-medium leading-snug text-foreground">{text}</span>
      <span className={cn(buttonVariants({ size: 'sm' }), 'shrink-0')}>{view}</span>
    </div>
  );
}
