// 现场, before it is opened: the board shrunk to one sheet of glass at the top of the Inbox. Five counts are
// the board's five columns; each Bot is one strip (its face, its own line, its Sessions as wordless dots in
// those columns); a Session that has stopped for the reader, or is stuck, gets one line of words. The strip
// at the bottom is the handle: a tap opens the board, on a phone a drag pulls it open.
// A Session has no face here: only a Bot does. Props only.
import { ChevronDown, ChevronRight } from 'lucide-react';
import clsx from 'clsx';

import { BotFace } from '@/components/workbench/bots/BotFace';

import { bots } from './cases';
import { type Lang, t } from './copy';
import { type Phase, PhaseDot, PhaseMark } from './marks';
import { count, type Lane, PHASES } from './sessions';

const QUIET: Phase[] = ['wait', 'done'];
const STRIP = 'relative bg-linear-to-b from-surface/65 to-surface/55 shadow-live-strip';

/** What a Bot itself has waiting on the reader: the way to that list. */
export function Asks({ n, lang, className }: { n: number; lang: Lang; className?: string }) {
  if (n === 0) return null;
  return (
    <span className={clsx('inline-flex shrink-0 items-center gap-0.5 whitespace-nowrap text-scope-row font-semibold text-foreground', className)}>
      {t(lang, 'live.asks', { n })}
      <ChevronRight className="size-3.5 text-muted" />
    </span>
  );
}

function Count({ n, phase, lang, phone }: { n: number; phase: Phase; lang: Lang; phone: boolean }) {
  return (
    <div className="flex min-w-0 flex-col items-start gap-1.5">
      <span className={clsx('font-bold tabular-nums leading-none tracking-tight', phone ? 'text-scope-title' : 'text-4xl', n === 0 ? 'text-muted/40' : QUIET.includes(phase) ? 'text-muted' : 'text-foreground')}>{n}</span>
      <span className={clsx('whitespace-nowrap text-muted', phone ? 'text-scope-meta' : 'text-scope-sentence')}>{t(lang, `live.phase.${phase}`)}</span>
    </div>
  );
}

function Dots({ lane, phase }: { lane: Lane; phase: Phase }) {
  return (
    <>
      {lane.sessions
        .filter((s) => s.phase === phase)
        .map((s) => (
          <PhaseDot key={s.id} phase={phase} />
        ))}
    </>
  );
}

/** One line of words: a Session stopped for the reader (its own sentence), or a stuck one (what it is stuck on). */
function Line({ title, text, phase, lang, phone }: { title: string; text: string; phase: Phase; lang: Lang; phone: boolean }) {
  return (
    <div className="flex items-center py-2.5">
      <span className={clsx('grid shrink-0 place-items-center', phone ? 'mr-3.5 w-2' : 'mr-3 w-7.5')}>
        <PhaseMark phase={phase} lang={lang} />
      </span>
      <span className={clsx('min-w-0 flex-1 leading-normal text-foreground', phone ? 'text-scope-heading' : 'text-scope-lead')}>
        <b className={clsx('font-semibold', phone ? 'block' : 'mr-3')}>{title}</b>
        {text}
      </span>
      <ChevronRight className="ml-2 size-4 shrink-0 text-muted" />
    </div>
  );
}

function BotStrip({ lane, lang, phone }: { lane: Lane; lang: Lang; phone: boolean }) {
  const bot = bots[lane.bot];
  const lines = lane.sessions.filter((s) => s.phase === 'you' || s.phase === 'stuck');
  const who = (
    <div className="flex min-w-0 flex-1 items-center gap-3">
      <BotFace avatar={bot.avatar} name={lane.name} size={phone ? 36 : 30} />
      <b className={clsx('truncate font-bold tracking-tight text-foreground', phone ? 'text-lg' : 'text-base')}>{lane.name}</b>
    </div>
  );
  return (
    <div className={clsx(STRIP, 'flex flex-col', phone ? 'px-5.5 pb-2.5 pt-4.5' : 'px-9 pb-3 pt-5')}>
      {phone ? (
        <>
          <div className="flex items-center">
            {who}
            <Asks n={lane.asks} lang={lang} className="text-scope-lead" />
          </div>
          <p className="line-clamp-2 pt-2 text-scope-lead text-muted">{lane.line}</p>
          <div className="grid grid-cols-5 pt-3">
            {PHASES.map((phase) => (
              <span key={phase} className="flex max-w-10.5 flex-wrap items-center gap-0.75 self-start">
                <Dots lane={lane} phase={phase} />
              </span>
            ))}
          </div>
        </>
      ) : (
        <>
          <div className="flex items-center">
            {who}
            {PHASES.map((phase) => (
              <span key={phase} className="flex w-25 shrink-0 flex-wrap items-center gap-1 pr-1">
                <Dots lane={lane} phase={phase} />
              </span>
            ))}
            <span className="flex w-29 shrink-0 justify-end">
              <Asks n={lane.asks} lang={lang} />
            </span>
          </div>
          <p className="truncate pl-10.5 pt-1 text-scope-row text-muted">{lane.line}</p>
        </>
      )}
      {lines.length > 0 && (
        <div className={clsx('flex flex-col', phone ? 'pt-2.5' : 'pt-2')}>
          {lines.map((s) => (
            <Line key={s.id} title={s.title} text={s.phase === 'stuck' ? t(lang, 'live.card.stuckOn', { what: s.waits ?? '' }) : (s.stopped ?? '')} phase={s.phase} lang={lang} phone={phone} />
          ))}
        </div>
      )}
    </div>
  );
}

/** The handle, as the summary's last strip (`open` false) or the pill that floats over the open board. */
export function HandleWords({ open, lang }: { open: boolean; lang: Lang }) {
  return (
    <span className="inline-flex items-center gap-1.5 text-scope-row font-semibold leading-none text-foreground">
      <ChevronDown className={clsx('size-4 text-muted', open && 'rotate-180')} />
      {t(lang, open ? 'live.collapse' : 'live.expand')}
    </span>
  );
}

export function Glance({ lanes, lang = 'zh', phone = false, className }: { lanes: Lane[]; lang?: Lang; phone?: boolean; className?: string }) {
  const counts = PHASES.map((phase) => <Count key={phase} n={count(lanes, phase)} phase={phase} lang={lang} phone={phone} />);
  const title = <h2 className="text-2xl font-bold tracking-tight text-foreground">{t(lang, 'live.title')}</h2>;
  return (
    <section className={clsx('flex flex-col overflow-hidden rounded-3xl shadow-live-sheet', className)}>
      <div className={clsx('relative bg-linear-to-b from-surface/90 to-surface/70', phone ? 'px-5.5 pb-4.5 pt-5.5' : 'px-9 pb-5.5 pt-6.5')}>
        <span aria-hidden className="pointer-events-none absolute inset-0 bg-linear-to-br from-surface/75 to-transparent to-30%" />
        {phone ? (
          <div className="relative flex flex-col gap-4">
            {title}
            <div className="grid grid-cols-5">{counts}</div>
          </div>
        ) : (
          <div className="relative flex items-start">
            <div className="min-w-0 flex-1 pt-1">{title}</div>
            {PHASES.map((phase, i) => (
              <div key={phase} className="w-25 shrink-0">
                {counts[i]}
              </div>
            ))}
            <span className="w-29 shrink-0" />
          </div>
        )}
      </div>
      {lanes.map((lane) => (
        <BotStrip key={lane.bot} lane={lane} lang={lang} phone={phone} />
      ))}
      <div className={clsx('relative grid place-items-center bg-linear-to-b from-surface/60 to-surface/50 shadow-live-foot', phone ? 'h-12' : 'h-11.5')}>
        <HandleWords open={false} lang={lang} />
      </div>
    </section>
  );
}
