// Proposal: the row of a message whose send could not be confirmed (ui/design: chat/queue-unconfirmed/*).
// Replaces the reconciling row in QueueStrip. One surface, no card inside it: the person's words and
// one status line. While the Turn runs it is the shipped sending line (chat.pendingSend.sending), with
// nothing to do; once the Turn has ended, 「未确认送达」 (owner, 12-15: a status, not a doubt) and the two
// things the person can do: send it again as a new message, or remove it. Avibe never resends it.
// New copy inline (zh and en); it moves to chat.queue.* when built. Props only.
import clsx from 'clsx';
import { Loader2, RotateCcw, Trash2 } from 'lucide-react';

import { Button } from '@/components/ui/button';

export type UnconfirmedMoment = 'running' | 'ended';

export const COPY = {
  zh: {
    running: '发送中…',
    ended: '未确认送达',
    sendAgain: '再发一次',
    remove: '删除',
  },
  en: {
    running: 'Sending…',
    ended: 'Delivery not confirmed',
    sendAgain: 'Send again',
    remove: 'Remove',
  },
} as const;

export function UnconfirmedRow({ text, moment, phone = false, lang = 'zh', pressed = false }: {
  text: string;
  moment: UnconfirmedMoment;
  phone?: boolean;
  lang?: 'zh' | 'en';
  pressed?: boolean;
}) {
  const c = COPY[lang];
  const ended = moment === 'ended';
  const status = (
    <span className={clsx('flex min-w-0 items-center gap-1.5', phone ? 'text-[12.5px]' : 'text-[11.5px]', ended ? 'text-gold-ink' : 'text-muted')}>
      {ended
        ? <span aria-hidden className="size-1.5 shrink-0 rounded-full bg-gold shadow-glow-dot-gold" />
        : <Loader2 aria-hidden className="size-3 shrink-0 animate-spin" />}
      <span className="min-w-0">{ended ? c.ended : c.running}</span>
    </span>
  );
  const actions = ended && (
    <span className="flex shrink-0 items-center gap-1">
      <Button
        variant="text"
        size={phone ? 'sm' : 'xs'}
        data-unconfirmed-send-again=""
        className={clsx('border border-mint/40 bg-mint-soft/60', phone ? 'h-10 px-3' : 'h-7 px-2.5', pressed && 'scale-[0.97] bg-mint-soft')}
      >
        <RotateCcw className="size-3.5" />
        {c.sendAgain}
      </Button>
      <Button
        variant="ghost"
        size="icon"
        aria-label={c.remove}
        title={c.remove}
        className={clsx('text-muted hover:bg-destructive/10 hover:text-destructive-ink', phone ? 'size-10' : 'size-7')}
      >
        <Trash2 className="size-3.5" />
      </Button>
    </span>
  );
  return (
    <div
      role="status"
      className={clsx(
        'rounded-xl border px-3.5 backdrop-blur-xl',
        'border-cyan/25 bg-cyan/[0.04]',
        phone ? 'py-3' : 'py-2.5',
      )}
    >
      {phone ? (
        <div className="flex flex-col gap-2">
          <p className="whitespace-pre-wrap break-words text-[15px] leading-snug text-foreground">{text}</p>
          <div className={clsx('flex items-center justify-between gap-3', ended && 'min-h-10')}>
            {status}
            {actions}
          </div>
        </div>
      ) : (
        <div className="flex items-center gap-4">
          <div className="flex min-w-0 flex-1 flex-col gap-0.5">
            <p className="truncate text-[13.5px] text-foreground">{text}</p>
            {status}
          </div>
          {actions}
        </div>
      )}
    </div>
  );
}

/** Drawn where QueueStrip sits, right above the composer, while the page itself shows no queue. */
export function AboveComposer({ above, inset, children }: { above: number; inset: number; children: React.ReactNode }) {
  // `above`: the composer's top edge in the frame; the row ends 12px over it.
  return (
    <div className="pointer-events-none absolute z-[60] -translate-y-full" style={{ top: above - 12, left: inset, right: inset }}>
      <div className="pointer-events-auto">{children}</div>
    </div>
  );
}
