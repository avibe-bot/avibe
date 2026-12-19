// What one Bot has waiting on the reader: its own asks and those of the Sessions it dispatched, most pressing
// first. It opens from 「N 件找你」 (a Bot's strip in the summary, its lane head on the board, the small entry
// above a conversation's composer): a popover on a desktop, a bottom sheet on a phone. Each row is led by the
// shapes of its questions; an answered one folds to one line (已定). Both shells are the shipped ones (the
// popover's surface, the menu sheet over the dialog scrim), so neither blurs anything of its own. Props only.
import { ArrowUpRight, ChevronDown, ChevronUp, Hand } from 'lucide-react';
import clsx from 'clsx';

import type { Decision } from './cases';
import { DecisionRow } from './decision';
import { WarmDot } from './marks';

export function AsksList({
  items,
  total,
  byHand = 0,
  settled = {},
  toBoard = false,
  wide = false,
  className,
}: {
  items: Decision[];
  /** How many this Bot has in all (the list shows the most pressing). */
  total: number;
  /** Things only the reader can do by hand, folded under the list. */
  byHand?: number;
  /** Decisions already answered, by id: drawn as one 已定 line. */
  settled?: Record<string, { text: string; at: string }>;
  /** In a conversation, the list links to the board. */
  toBoard?: boolean;
  /** Where the list has a desktop page's width: each row is one line (the title, what it holds up, the answer). */
  wide?: boolean;
  className?: string;
}) {
  return (
    <div className={clsx('flex flex-col', className)}>
      <header className={clsx('flex items-center gap-3 py-3', wide ? 'px-5' : 'px-4')}>
        <h2 className="text-scope-heading font-semibold text-foreground">找你</h2>
        <span className="text-scope-heading font-semibold tabular-nums text-muted">{total}</span>
        {toBoard && (
          <span className="ml-auto inline-flex items-center gap-1 text-scope-body font-medium text-cyan-ink">
            现场
            <ArrowUpRight className="size-3.5" />
          </span>
        )}
      </header>
      <div className="flex flex-col divide-y divide-border border-t border-border">
        {items.map((decision) => (
          <DecisionRow key={decision.id} decision={decision} settled={settled[decision.id]} stacked={!wide} />
        ))}
      </div>
      {byHand > 0 && (
        <div className="flex items-center gap-3 border-t border-border px-4 py-3 text-scope-body font-medium text-muted">
          <span className="flex w-11 shrink-0">
            <Hand className="size-4" />
          </span>
          还有 {byHand} 件要你亲手做
          <ChevronDown className="ml-auto size-4" />
        </div>
      )}
    </div>
  );
}

/** The small way in above a conversation's composer: how much waits on the reader here. Absent when nothing does. */
export function AsksEntry({ n, open = false }: { n: number; open?: boolean }) {
  return (
    <span className={clsx('inline-flex items-center gap-2 self-start rounded-full border border-edge px-3 py-1.5 text-scope-body font-semibold text-foreground backdrop-blur-xl', open ? 'bg-surface shadow-elevation-2' : 'bg-surface/80 shadow-elevation-1')}>
      <WarmDot />
      {n} 件找你
      {open ? <ChevronDown className="size-3.5 text-muted" /> : <ChevronUp className="size-3.5 text-muted" />}
    </span>
  );
}

/** The list on a desktop: the shipped popover surface, under whatever opened it. */
export function AsksPopover({ children, className }: { children: React.ReactNode; className?: string }) {
  return <div className={clsx('w-xl overflow-hidden rounded-2xl border border-edge bg-popover shadow-elevation-2', className)}>{children}</div>;
}

/** The list on a phone: the shipped bottom sheet over the shipped dialog scrim. */
export function AsksSheet({ children }: { children: React.ReactNode }) {
  return (
    <div className="absolute inset-0 z-50 flex items-end bg-background/70 backdrop-blur-sm">
      <div className="flex max-h-5/6 w-full flex-col overflow-hidden rounded-t-3xl border-t border-edge bg-popover pb-6 shadow-elevation-3-up">
        <span aria-hidden className="mx-auto mt-2.5 h-1.5 w-10 shrink-0 rounded-full bg-border-strong" />
        {children}
      </div>
    </div>
  );
}
