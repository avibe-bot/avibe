// One Session, opened from its card: its whole self-description in its own words, its ask when it has
// something for the reader (找你), a line to ask it something, the way into its conversation. On a desktop it is a panel of glass
// at the right edge of the board (it does not move; its content slides in). On a phone it is a bottom sheet
// (it moves, so it does not blur; the still layer behind it does). Props only.
import { ArrowUp, ArrowUpRight, ChevronRight, MessageSquare, Mic, X } from 'lucide-react';
import clsx from 'clsx';

import { Button } from '@/components/ui/button';
import { BotFace } from '@/components/workbench/bots/BotFace';

import { bots } from './cases';
import { type Lang, t } from './copy';
import { PhaseMark } from './marks';
import type { Digest, Lane, Sess } from './sessions';

export function SessionPanel({
  session,
  lane,
  digest,
  lang = 'zh',
  form = 'side',
  children,
  className,
}: {
  session: Sess;
  lane: Lane;
  digest?: Digest;
  lang?: Lang;
  form?: 'side' | 'sheet';
  /** Its ask for the reader, as a line (`AskLine`): it opens the message. */
  children?: React.ReactNode;
  className?: string;
}) {
  const bot = lane.bot ? bots[lane.bot] : null;
  const sheet = form === 'sheet';
  return (
    <aside
      className={clsx(
        'relative flex flex-col overflow-hidden',
        sheet ? 'rounded-t-3xl bg-linear-to-b from-surface/90 to-surface/80 shadow-elevation-3-up' : 'rounded-3xl bg-linear-to-b from-surface/80 to-surface/65 shadow-live-panel backdrop-blur-2xl backdrop-saturate-150',
        className,
      )}
    >
      {sheet && <span aria-hidden className="mx-auto mt-2.5 h-1 w-10 shrink-0 rounded-full bg-muted/35" />}
      <header className={clsx('flex flex-col gap-2 px-5.5 pb-4.5', sheet ? 'pt-4' : 'pt-5')}>
        <div className="flex items-center gap-2 text-scope-row text-muted">
          {bot && <BotFace avatar={bot.avatar} name={lane.name} size={20} />}
          <span className="font-semibold text-foreground">{lane.name}</span>
          {session.parent && (
            <span className="flex min-w-0 items-center gap-1.5">
              <ChevronRight className="size-3 shrink-0" />
              <span className="truncate">{session.parent}</span>
            </span>
          )}
          <X role="img" aria-label={t(lang, 'live.panel.close')} className="ml-auto size-4 shrink-0" />
        </div>
        <h2 className="text-xl font-bold tracking-tight text-foreground">{session.title}</h2>
        <span className="flex items-center gap-2 text-scope-row">
          <PhaseMark phase={session.phase} hold={session.hold} lang={lang} />
          <span className="font-semibold text-foreground">{t(lang, `live.phase.${session.phase}`)}</span>
          <span className="text-muted">· {t(lang, 'live.panel.wrote', { age: session.age })}</span>
        </span>
      </header>
      <div className={clsx('flex min-h-0 flex-1 flex-col gap-4 overflow-hidden border-t border-border px-5.5 pt-4.5', sheet && children ? 'pb-0' : 'pb-4.5')}>
        {digest?.rows.map((row) => (
          <div key={row.label} className="flex flex-col gap-1">
            <span className="text-scope-meta font-medium text-muted">{row.label}</span>
            <p className="text-scope-lead leading-relaxed text-foreground">{row.text}</p>
          </div>
        ))}
        {children && (
          <div className="flex flex-col gap-1">
            <span className="text-scope-meta font-medium text-muted">{t(lang, 'live.panel.finds')}</span>
            <div className={clsx('-mx-5.5 border-t border-border px-5.5 py-0.5', !sheet && 'border-b')}>{children}</div>
          </div>
        )}
      </div>
      <footer className="flex flex-col gap-3 border-t border-border px-5.5 py-4.5">
        <div className="flex items-center gap-2 rounded-xl bg-surface/55 py-1.5 pl-3.5 pr-1.5 shadow-elevation-0">
          <span className="flex-1 text-scope-lead text-muted">{t(lang, 'live.panel.ask')}</span>
          <span className="grid size-8 place-items-center rounded-lg text-muted">
            <Mic className="size-4" />
          </span>
          <span className="grid size-8 place-items-center rounded-lg bg-foreground/10 text-muted">
            <ArrowUp className="size-4" />
          </span>
        </div>
        <Button type="button" variant="secondary" size="sm" className="w-full">
          <MessageSquare className="size-4" />
          {t(lang, 'live.panel.toChat')}
          <ArrowUpRight className="size-3.5 text-muted" />
        </Button>
      </footer>
    </aside>
  );
}
