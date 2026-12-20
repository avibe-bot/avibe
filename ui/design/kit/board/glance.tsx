// 现场, before it is opened: one sheet of glass at the top of the Inbox. The head says 「现场」 and nothing
// else, except on a day with nothing for the reader, when it says so. Each Bot is one strip: its face, its
// name, its own line, its Sessions as one row of wordless dots in the board's column order, and what it has
// waiting on the reader (「N 件找你」, the only number on the sheet). A Session that has stopped for the
// reader, or is stuck, gets one line of words under its Bot. The strip at the bottom is the handle: a tap
// opens the board, on a phone a drag pulls it open.
// There are no column counts here: a count would only repeat the dots beside it or the lines under it. The
// counts belong to the open board (`board.tsx`). The owner asked for fewer numbers on 2026-12-20 and picked
// this form. A Session has no face here: only a Bot does. Props only.
import { ChevronDown, ChevronRight } from 'lucide-react';
import clsx from 'clsx';

import { BotFace } from '@/components/workbench/bots/BotFace';

import { bots } from './cases';
import { type Lang, t } from './copy';
import { type Phase, PhaseDot, PhaseMark } from './marks';
import { type Lane, PHASES } from './sessions';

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

/** A Bot's Sessions as one row of wordless dots, in the board's column order (等你, 卡住, 推进中, 等待中,
 *  今天完成), with a little air between one state and the next. A long row wraps. */
function Field({ lane, phone }: { lane: Lane; phone: boolean }) {
  return (
    <span className={clsx('flex min-w-0 flex-wrap items-center gap-y-1', phone ? 'gap-x-2' : 'gap-x-2.5')}>
      {PHASES.map((phase) => {
        const sessions = lane.sessions.filter((s) => s.phase === phase);
        if (sessions.length === 0) return null;
        return (
          <span key={phase} className="flex flex-wrap items-center gap-0.75">
            {sessions.map((s) => (
              <PhaseDot key={s.id} phase={phase} />
            ))}
          </span>
        );
      })}
    </span>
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
  const face = <BotFace avatar={bot.avatar} name={lane.name} size={phone ? 36 : 30} />;
  const name = <b className={clsx('truncate font-bold tracking-tight text-foreground', phone ? 'text-lg' : 'text-base')}>{lane.name}</b>;
  return (
    <div className={clsx(STRIP, 'flex flex-col', phone ? 'px-5.5 pt-4' : 'px-9 pt-4', lines.length > 0 ? 'pb-2' : phone ? 'pb-3.5' : 'pb-4')}>
      {phone ? (
        <>
          <div className="flex items-center gap-3">
            {face}
            <span className="flex min-w-0 flex-1">{name}</span>
            <Asks n={lane.asks} lang={lang} className="text-scope-lead" />
          </div>
          <p className="line-clamp-2 pt-1.75 text-scope-lead text-muted">{lane.line}</p>
          <div className="pt-2.75">
            <Field lane={lane} phone />
          </div>
        </>
      ) : (
        // The name keeps its width and the sentence yields first; the dots and the count sit in two fixed
        // columns, so they line up from one Bot to the next.
        <div className="flex items-center">
          <div className="flex min-w-0 items-center gap-3">
            {face}
            {name}
          </div>
          <p className="ml-3.5 mr-7 min-w-0 flex-1 truncate text-scope-row text-muted">{lane.line}</p>
          <span className="flex w-71 shrink-0">
            <Field lane={lane} phone={false} />
          </span>
          <span className="flex w-29 shrink-0 justify-end">
            <Asks n={lane.asks} lang={lang} />
          </span>
        </div>
      )}
      {lines.length > 0 && (
        <div className={clsx('flex flex-col', phone ? 'pt-2.5' : 'pt-1.5')}>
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

/** Nothing waits on the reader: no Bot has anything for them, no Session has stopped for them, none is stuck. */
const clear = (lanes: Lane[]) => lanes.every((lane) => lane.asks === 0 && lane.sessions.every((s) => s.phase !== 'you' && s.phase !== 'stuck'));

export function Glance({ lanes, lang = 'zh', phone = false, className }: { lanes: Lane[]; lang?: Lang; phone?: boolean; className?: string }) {
  return (
    <section className={clsx('flex flex-col overflow-hidden rounded-3xl shadow-live-sheet', className)}>
      <div className={clsx('relative bg-linear-to-b from-surface/90 to-surface/70', phone ? 'px-5.5 pb-3 pt-4.5' : 'px-9 pb-3.5 pt-5')}>
        <span aria-hidden className="pointer-events-none absolute inset-0 bg-linear-to-br from-surface/75 to-transparent to-30%" />
        <div className="relative flex items-center justify-between gap-4">
          <h2 className={clsx('text-2xl font-bold tracking-tight text-foreground', phone ? 'leading-7' : 'leading-7.5')}>{t(lang, 'live.title')}</h2>
          {clear(lanes) && <span className="whitespace-nowrap text-scope-row text-muted">{t(lang, 'live.clear')}</span>}
        </div>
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
