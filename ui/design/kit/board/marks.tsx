// The small marks the board's components share. Shape says what kind of thing it is, colour says only how
// pressing it is: a card's face stays neutral glass, and the one warm thing is a small flat dot. It means one
// thing everywhere: an ask whose author has stopped until the reader answers, on the ask itself and on the
// Session that wrote it. Nothing glows: weight comes from position and font weight. Props only; these are
// meant to become Show Page base components.
import { Check, Fingerprint, Hand } from 'lucide-react';
import clsx from 'clsx';

import type { When } from './asks';
import type { QType, Urgency } from './cases';
import { type Lang, t } from './copy';

/** What kind of answer a question takes, as the shape of its control: a circle is pick one, a square is
 *  pick several, a line is write something, a fingerprint is approve with Passkey, a hand is do it yourself.
 *  Filled mint once answered; ringed while it is the open one. */
export function TypeGlyph({ type, done = false, current = false, small = false, className }: { type: QType; done?: boolean; current?: boolean; /** In a list row: smaller, so three fit in the row's lead. */ small?: boolean; className?: string }) {
  const box = small ? 'size-3' : 'size-4';
  const tone = done ? 'border-mint bg-mint text-primary-foreground' : current ? 'border-foreground text-foreground' : 'border-muted/70 text-muted';
  if (type === 'approve' || type === 'do') {
    const Icon = type === 'approve' ? Fingerprint : Hand;
    return (
      <span className={clsx('inline-grid shrink-0 place-items-center', small ? 'size-4' : 'size-4', done ? 'text-mint-ink' : current ? 'text-foreground' : 'text-muted', className)}>
        <Icon className="size-4" strokeWidth={done ? 2.4 : 1.8} />
      </span>
    );
  }
  if (type === 'text') {
    return (
      <span className={clsx('inline-flex shrink-0 items-end justify-center pb-0.5', box, className)}>
        <span className={clsx('h-0.5 rounded-full', small ? 'w-3' : 'w-3.5', done ? 'bg-mint' : current ? 'bg-foreground' : 'bg-muted/70')} />
      </span>
    );
  }
  return (
    <span className={clsx('inline-grid shrink-0 place-items-center', small ? 'border' : 'border-2', box, type === 'one' ? 'rounded-full' : small ? 'rounded-xs' : 'rounded-sm', tone, className)}>
      {done && <Check className={small ? 'size-2' : 'size-2.5'} strokeWidth={3.5} />}
    </span>
  );
}

/** A decision's questions as a row of their shapes: how much is asked, of what kind, and how far along. */
export function Signature({ types, done = 0, current, small = false, className }: { types: QType[]; done?: number; current?: number; small?: boolean; className?: string }) {
  return (
    <span className={clsx('inline-flex shrink-0 items-center gap-1', className)}>
      {types.map((type, index) => (
        <TypeGlyph key={index} type={type} done={index < done} current={index === current} small={small} />
      ))}
    </span>
  );
}

/** 停着等: a small flat warm dot (`--color-warm`). No glow, no ring, no pulse. */
export function WarmDot({ className }: { className?: string }) {
  return <span className={clsx('inline-block size-2 shrink-0 rounded-full bg-warm', className)} />;
}

/** The one small element that says how pressing an answer is. Warm only when a Session has stopped for it. */
export function Hold({ urgency, children, className }: { urgency: Urgency; children: React.ReactNode; className?: string }) {
  if (urgency === 'blocking') {
    return (
      <span className={clsx('inline-flex min-w-0 items-center gap-1.5 text-scope-body font-semibold text-foreground', className)}>
        <WarmDot />
        <span className="truncate">{children}</span>
      </span>
    );
  }
  return (
    <span className={clsx('inline-flex min-w-0 items-center gap-1.5 text-scope-body', urgency === 'today' ? 'font-medium text-foreground' : 'text-muted', className)}>
      {urgency === 'today' && <span className="size-1.5 shrink-0 rounded-full bg-foreground" />}
      <span className="truncate">{children}</span>
    </span>
  );
}

/** How pressing an ask is, as its author wrote it: the warm dot when the author's work has stopped for it, a
 *  small ink dot when it is for today, nothing when there is no hurry. `slot` keeps the mark's place empty, so
 *  a column of lines stays aligned. */
export function WhenMark({ when, lang = 'zh', slot = false, className }: { when: When; lang?: Lang; slot?: boolean; className?: string }) {
  if (when === 'whenever') return slot ? <span aria-hidden className={clsx('inline-block size-2 shrink-0', className)} /> : null;
  return <span role="img" aria-label={t(lang, `live.when.${when}`)} className={clsx('inline-block shrink-0 rounded-full', when === 'blocked' ? 'size-2 bg-warm' : 'size-1.5 bg-foreground', className)} />;
}

/** The state of a Session's work. Whether it has stopped for the reader is not a state of its own: such a
 *  Session is waiting, and carries the warm dot (`hold`). */
export type Phase = 'stuck' | 'go' | 'wait' | 'done';

const LOOK: Record<Phase, string> = {
  stuck: 'bg-destructive',
  go: 'bg-mint',
  wait: 'border border-mint/80',
  done: 'bg-muted/35',
};

/** A Session's state, as the mark on its card: red is stuck, mint moves, a hollow ring waits, grey is done.
 *  `hold`: it has stopped until the reader answers its ask, so the mark is the warm dot. Flat, the same in
 *  every size. Built, the mint one pulses slowly (docs/plans/2026-12-20-live-board.md §3.1); a frame draws it
 *  still. */
export function PhaseMark({ phase, hold = false, lang = 'zh', label, className }: { phase: Phase; hold?: boolean; lang?: Lang; /** What the mark says where it is not a Session's state. */ label?: string; className?: string }) {
  return <span role="img" aria-label={label ?? (hold ? t(lang, 'live.when.blocked') : t(lang, `live.phase.${phase}`))} className={clsx('inline-block size-2 shrink-0 rounded-full', hold ? 'bg-warm' : LOOK[phase], className)} />;
}

/** The same mark as one dot of the dot field (the summary, the phone's strip): smaller, and wordless. */
export function PhaseDot({ phase, hold = false, className }: { phase: Phase; hold?: boolean; className?: string }) {
  return <span aria-hidden className={clsx('inline-block size-1.5 shrink-0 rounded-full', hold ? 'bg-warm' : LOOK[phase], className)} />;
}
