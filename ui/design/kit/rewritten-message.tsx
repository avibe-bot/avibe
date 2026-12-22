// A Bot's latest message, which it can rewrite in place until the person replies, or withdraw (proposal;
// ui/design: chat/rewritten-message/*). The row is ChatMessageRow's agent row, built from the shipped parts
// (the Bot's avatar, the agent bubble, the transcript's paragraph styles, the quick replies), with what the
// proposal adds:
//   - a stamp in the head, after the name: when it was last rewritten, that it is being rewritten, or that
//     it was withdrawn (then the head is the whole row);
//   - one line at the foot of the bubble when it was rewritten since the reader last saw it;
//   - the poses of the moment a new version lands: the words that changed and the button block leave, the
//     new words come over a wash, the new block comes last.
// When the row ships, the frames switch to ChatMessageRow and this file goes.
import type { ReactNode } from 'react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';

import { BotAvatar } from '@/components/ui/bot-avatar';
import { AGENT_BUBBLE } from '@/components/workbench/chatBubble';
import { QuickReplies } from '@/components/workbench/QuickReplies';
import { DEFAULT_CHAT_MESSAGE_FONT_SIZE } from '@/lib/chatDisplay';
import type { BotAvatar as BotAvatarSpec } from '@/lib/bots';

/** One paragraph of the message, and where it is in the moment a new version lands. */
export type Paragraph =
  | string
  | {
      text: string;
      /** The words: `gone` once the old ones have left (their place is kept), `half` mid cross-fade. */
      ink?: 'gone' | 'half';
      /** The wash under a paragraph that changed: `full` as its new words land, `half` on its way out. */
      wash?: 'full' | 'half';
    };

/** The quick replies under the message. */
export type Block = {
  options: string[];
  /** `stood-down`: a rewrite is on its way, so they take no tap and do not look as if they would;
   *  `held`: the old block has left and the new one has not come yet (its place is kept). */
  state?: 'live' | 'stood-down' | 'held';
  chosen?: string;
};

const noChoice = () => false;

/** The line at the foot of the bubble: the mark of the unread divider (mint dot, mint label), without its rules. */
export function SinceLine({ children, place = 'foot' }: { children: ReactNode; place?: 'foot' | 'top' }) {
  return (
    <p data-since-line="" className={clsx('flex items-center gap-1.5 text-[11px] font-medium leading-4 text-mint-ink', place === 'foot' ? 'mt-2' : 'mb-2')}>
      <span className="size-1.5 shrink-0 rounded-full bg-mint" aria-hidden="true" />
      <span>{children}</span>
    </p>
  );
}

/** The stamp after the Bot's name: quieter than the name, and never cut (a long name gives way first). */
export function HeadStamp({ children }: { children: ReactNode }) {
  return (
    <span data-head-stamp="" className="shrink-0 whitespace-nowrap text-[11px] tabular-nums text-muted">
      {children}
    </span>
  );
}

export function RewrittenMessage({
  name,
  avatar,
  stamp,
  paragraphs = [],
  since,
  sincePlace = 'foot',
  block,
  time,
  edited = false,
}: {
  name: string;
  avatar: BotAvatarSpec | null;
  stamp?: ReactNode;
  /** A withdrawn message has none: its head is the whole row. */
  paragraphs?: Paragraph[];
  /** The line's words, when the message was rewritten since the reader last saw it. */
  since?: ReactNode;
  sincePlace?: 'foot' | 'top';
  block?: Block;
  /** When the message was first sent: the row's foot, shown as every row shows it (on hover; always on touch).
   *  A withdrawn message keeps the foot's place and shows nothing in it: its stamp is its time. */
  time?: string;
  /** The person edited this message in the context editor: the row's shipped tag, after the stamp, so the
   *  name and the stamp still read as one phrase. */
  edited?: boolean;
}) {
  const { t } = useTranslation();
  const withdrawn = paragraphs.length === 0;
  return (
    <div data-rewritten-message="" className="flex w-full justify-start">
      {/* As ChatMessageRow's agent row: the column, its head, the bubble, the quick replies. */}
      <div className="group/message flex max-w-[min(92%,860px)] flex-col items-start gap-1">
        <div className="flex max-w-full items-center gap-2 px-0.5">
          <BotAvatar avatar={avatar} name={name} size={24} />
          <span className="min-w-0 truncate text-[11px] font-medium text-muted">{name}</span>
          {stamp ? <HeadStamp>{stamp}</HeadStamp> : null}
          {edited && (
            <span data-message-edited="" className="shrink-0 rounded border border-gold/35 bg-gold/10 px-1.5 py-px text-[10px] leading-tight text-gold-ink">
              {t('chat.messageEditedTag')}
            </span>
          )}
        </div>
        {paragraphs.length > 0 && (
          <div className={AGENT_BUBBLE} style={{ fontSize: DEFAULT_CHAT_MESSAGE_FONT_SIZE }}>
            {since && sincePlace === 'top' ? <SinceLine place="top">{since}</SinceLine> : null}
            <div className="vr-markdown vr-markdown--inherit-size">
              {paragraphs.map((each, index) => {
                const para = typeof each === 'string' ? { text: each } : each;
                return (
                  <p key={index} className="relative isolate">
                    {para.wash && (
                      <span
                        data-wash=""
                        aria-hidden="true"
                        className={clsx('pointer-events-none absolute -inset-x-1.5 -inset-y-0.5 -z-10 rounded-md bg-mint-soft', para.wash === 'half' && 'opacity-50')}
                      />
                    )}
                    <span className={clsx(para.ink === 'gone' && 'opacity-0', para.ink === 'half' && 'opacity-50')}>{para.text}</span>
                  </p>
                );
              })}
            </div>
            {since && sincePlace === 'foot' ? <SinceLine>{since}</SinceLine> : null}
          </div>
        )}
        {block && (
          <div className={clsx(block.state === 'held' && 'invisible')} aria-hidden={block.state === 'held' || undefined}>
            <QuickReplies options={block.options} chosen={block.chosen ?? null} readOnly={block.state === 'stood-down' || block.state === 'held'} onChoose={noChoice} />
          </div>
        )}
        {time && (
          <span
            aria-hidden={withdrawn || undefined}
            className={clsx(
              'inline-flex max-w-full flex-wrap items-center gap-x-1.5 gap-y-0.5 px-1 font-mono text-[10px] text-muted',
              withdrawn ? 'invisible' : 'opacity-0 group-hover/message:opacity-100 group-focus-within/message:opacity-100 pointer-coarse:opacity-100',
            )}
          >
            <span className="whitespace-nowrap">{time}</span>
          </span>
        )}
      </div>
    </div>
  );
}

/** One instant of a moment: when, what happens (with the motion tokens it runs on), and the row as it stands then. */
export type Pose = { at: string; what: ReactNode; row: ReactNode };

/** A moment as a strip of its key poses, read downward: the timed specification of a change the row makes. */
export function Storyboard({ title, note, poses }: { title: string; note?: ReactNode; poses: Pose[] }) {
  return (
    <div data-storyboard="" className="flex min-h-full flex-col bg-background p-6 text-foreground">
      <h2 className="text-sm font-semibold">{title}</h2>
      {note ? <p className="mt-1 max-w-prose text-xs leading-5 text-muted">{note}</p> : null}
      <ol className="mt-4 flex flex-col">
        {poses.map((pose) => (
          <li key={pose.at} className="flex gap-6 border-t border-border py-4">
            <div className="w-64 shrink-0">
              <p className="font-mono text-xs font-medium text-mint-ink">{pose.at}</p>
              <div className="mt-1 text-xs leading-5 text-muted">{pose.what}</div>
            </div>
            <div className="min-w-0 flex-1">{pose.row}</div>
          </li>
        ))}
      </ol>
    </div>
  );
}
