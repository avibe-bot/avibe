// 现场, before it is opened: one sheet of glass at the top of the Inbox. The head says 「现场」, and on a day
// with nothing for the reader it also says so. Each Bot is one strip: its face, its name, its own line, and
// its Sessions as one row of wordless dots in the board's column order. Under that row are the Bot's asks:
// the two most pressing, one line each, and then 「还有 N 件」, which opens the whole list. The strip at the
// bottom is the handle: a tap opens the board, on a phone a drag pulls it open.
// One concept, 找你 (the owner, 2026-12-20): a line of words here is an ask and nothing else, and no count
// stands beside lines it does not explain. The dots say work only; a Session that has stopped for the reader
// is a waiting one whose dot is warm, the same dot as on its ask. A stuck Session that asks nothing gets no
// line: it is the red dot, and a card on the board.
// A Session has no face here: only a Bot does. Props only.
import { ChevronDown, ChevronRight } from 'lucide-react';
import clsx from 'clsx';

import { BotFace } from '@/components/workbench/bots/BotFace';

import { type Ask, listed, open, tail } from './asks';
import { bots } from './cases';
import { type Lang, t } from './copy';
import { PhaseDot, WhenMark } from './marks';
import { type Lane, PHASES } from './sessions';
import { Subject } from './subject';

const STRIP = 'relative bg-linear-to-b from-surface/65 to-surface/55 shadow-live-strip';

/** What a Bot has waiting on the reader, as a count: the way to its list from a lane head on the board. */
export function Asks({ n, lang, className }: { n: number; lang: Lang; className?: string }) {
  if (n === 0) return null;
  return (
    <span className={clsx('inline-flex shrink-0 items-center gap-0.5 whitespace-nowrap text-scope-row font-semibold text-foreground', className)}>
      {t(lang, 'live.asks', { n })}
      <ChevronRight className="size-3.5 text-muted" />
    </span>
  );
}

/** A Bot's Sessions as one row of wordless dots, in the board's column order (卡住, 推进中, 等待中, 今天完成),
 *  with a little air between one state and the next. A long row wraps. */
function Field({ lane, phone }: { lane: Lane; phone: boolean }) {
  return (
    <span className={clsx('flex min-w-0 flex-wrap items-center gap-y-1', phone ? 'gap-x-2' : 'gap-x-2.5')}>
      {PHASES.map((phase) => {
        const sessions = lane.sessions.filter((s) => s.phase === phase);
        if (sessions.length === 0) return null;
        return (
          <span key={phase} className="flex flex-wrap items-center gap-0.75">
            {sessions.map((s) => (
              <PhaseDot key={s.id} phase={phase} hold={s.hold} />
            ))}
          </span>
        );
      })}
    </span>
  );
}

const ROW = 'flex items-center py-2.5';
const MARK = (phone: boolean) => clsx('grid shrink-0 place-items-center', phone ? 'mr-3.5 w-2' : 'mr-3 w-7.5');

/** One ask as a line: how pressing it is, and its subject. It opens the message. */
export function AskLine({ ask, lang = 'zh', phone = false }: { ask: Ask; lang?: Lang; phone?: boolean }) {
  return (
    <div className={ROW}>
      <span className={MARK(phone)}>
        <WhenMark when={ask.when} lang={lang} />
      </span>
      <span className={clsx('min-w-0 flex-1 leading-normal text-foreground', ask.when === 'blocked' ? 'font-semibold' : 'font-medium', phone ? 'line-clamp-2 text-scope-heading' : 'truncate text-scope-lead')}>
        <Subject ask={ask} lang={lang} />
      </span>
      <ChevronRight className="ml-2 size-4 shrink-0 text-muted" />
    </div>
  );
}

/** The line that continues the asks and opens the Bot's list. */
function Tail({ text, phone }: { text: string; phone: boolean }) {
  return (
    <div className={ROW}>
      <span className={MARK(phone)} />
      <span className="min-w-0 flex-1 text-scope-row font-semibold text-muted">{text}</span>
      <ChevronRight className="ml-2 size-4 shrink-0 text-muted" />
    </div>
  );
}

function BotStrip({ lane, asks, lang, phone }: { lane: Lane; asks: Ask[]; lang: Lang; phone: boolean }) {
  const bot = bots[lane.bot];
  const lines = open(asks).slice(0, 2);
  const more = tail(asks, lines.length, lang);
  const below = lines.length > 0 || more !== null;
  const face = <BotFace avatar={bot.avatar} name={lane.name} size={phone ? 36 : 30} />;
  const name = <b className={clsx('truncate font-bold tracking-tight text-foreground', phone ? 'text-lg' : 'text-base')}>{lane.name}</b>;
  return (
    <div className={clsx(STRIP, 'flex flex-col', phone ? 'px-5.5 pt-4' : 'px-9 pt-4', below ? 'pb-2' : phone ? 'pb-3.5' : 'pb-4')}>
      {phone ? (
        <>
          <div className="flex items-center gap-3">
            {face}
            <span className="flex min-w-0 flex-1">{name}</span>
          </div>
          <p className="line-clamp-2 pt-1.75 text-scope-lead text-muted">{lane.line}</p>
          <div className="pt-2.75">
            <Field lane={lane} phone />
          </div>
        </>
      ) : (
        // The name keeps its width and the sentence yields first; the dots sit in a fixed column at the end,
        // so they line up from one Bot to the next.
        <div className="flex items-center">
          <div className="flex min-w-0 items-center gap-3">
            {face}
            {name}
          </div>
          <p className="ml-3.5 mr-7 min-w-0 flex-1 truncate text-scope-row text-muted">{lane.line}</p>
          <span className="flex w-71 shrink-0">
            <Field lane={lane} phone={false} />
          </span>
        </div>
      )}
      {below && (
        <div className={clsx('flex flex-col', phone ? 'pt-2.5' : 'pt-1.5')}>
          {lines.map((ask) => (
            <AskLine key={ask.id} ask={ask} lang={lang} phone={phone} />
          ))}
          {more !== null && <Tail text={more} phone={phone} />}
        </div>
      )}
    </div>
  );
}

/** What waits on the reader from Sessions in no Bot's lane (a Session of no Bot, the command line): one
 *  last strip, named instead of faced, with the same lines and tail. It has no sentence and no dots: those
 *  Sessions are not on the board. */
function OthersStrip({ asks, lang, phone }: { asks: Ask[]; lang: Lang; phone: boolean }) {
  const lines = open(asks).slice(0, 2);
  const more = tail(asks, lines.length, lang);
  return (
    <div className={clsx(STRIP, 'flex flex-col pb-2 pt-3.5', phone ? 'px-5.5' : 'px-9')}>
      <b className={clsx('text-scope-row font-semibold text-muted', !phone && 'pl-10.5')}>{t(lang, 'live.asks.others')}</b>
      <div className="flex flex-col pt-1">
        {lines.map((ask) => (
          <AskLine key={ask.id} ask={ask} lang={lang} phone={phone} />
        ))}
        {more !== null && <Tail text={more} phone={phone} />}
      </div>
    </div>
  );
}

/** The handle, as the summary's last strip (`open` false) or the pill that floats over the open board. */
export function HandleWords({ open: opened, lang }: { open: boolean; lang: Lang }) {
  return (
    <span className="inline-flex items-center gap-1.5 text-scope-row font-semibold leading-none text-foreground">
      <ChevronDown className={clsx('size-4 text-muted', opened && 'rotate-180')} />
      {t(lang, opened ? 'live.collapse' : 'live.expand')}
    </span>
  );
}

/** `asks` is everything listed for the reader; each Bot's strip takes its own, and what is in no Bot's lane
 *  gets a last strip of its own. */
export function Glance({ lanes, asks, lang = 'zh', phone = false, className }: { lanes: Lane[]; asks: Ask[]; lang?: Lang; phone?: boolean; className?: string }) {
  const others = listed(asks, null);
  return (
    <section className={clsx('flex flex-col overflow-hidden rounded-3xl shadow-live-sheet', className)}>
      <div className={clsx('relative bg-linear-to-b from-surface/90 to-surface/70', phone ? 'px-5.5 pb-3 pt-4.5' : 'px-9 pb-3.5 pt-5')}>
        <span aria-hidden className="pointer-events-none absolute inset-0 bg-linear-to-br from-surface/75 to-transparent to-30%" />
        <div className="relative flex items-center justify-between gap-4">
          <h2 className={clsx('text-2xl font-bold tracking-tight text-foreground', phone ? 'leading-7' : 'leading-7.5')}>{t(lang, 'live.title')}</h2>
          {open(asks).length === 0 && <span className="whitespace-nowrap text-scope-row text-muted">{t(lang, 'live.clear')}</span>}
        </div>
      </div>
      {lanes.map((lane) => (
        <BotStrip key={lane.bot} lane={lane} asks={listed(asks, lane.bot)} lang={lang} phone={phone} />
      ))}
      {others.length > 0 && <OthersStrip asks={others} lang={lang} phone={phone} />}
      <div className={clsx('relative grid place-items-center bg-linear-to-b from-surface/60 to-surface/50 shadow-live-foot', phone ? 'h-12' : 'h-11.5')}>
        <HandleWords open={false} lang={lang} />
      </div>
    </section>
  );
}
