// 现场, opened: a situation board, not a task system. It shows work, not asks. Columns are the states of
// work (卡住 | 推进中 | 等待中 | 今天完成), lanes are Bots, a card is a Session; a card changes column by
// itself when its Session's own self-description changes. Nothing is dragged and nothing is created here.
//   SessionCard   full (title, what it is doing, what it is stuck on, who dispatched it) | dense (two lines,
//                 the two quiet columns)
//   Board         desktop: column heads floating over the lanes
//   BoardPhone    a strip of four counts and dots over one column, the next one showing its edge
// There is no column for "waiting on the reader": a Session that has stopped for them is a waiting one. It
// comes first in 等待中, on a solid card, with the warm dot of its ask and a small 「找你」; a Session whose ask
// does not stop it carries 「找你」 alone. What a Bot has for the reader in all sits on its lane head
// (N 件找你) and opens its list. Weight comes from position and font weight; nothing glows. Props only.
import { CornerDownRight } from 'lucide-react';
import clsx from 'clsx';

import { BotFace } from '@/components/workbench/bots/BotFace';

import { bots } from './cases';
import { type Lang, t } from './copy';
import { Asks, HandleWords } from './glance';
import { type Phase, PhaseDot, PhaseMark } from './marks';
import { count, type Lane, PHASES, type Sess, total } from './sessions';

const QUIET: Phase[] = ['wait', 'done'];
const GRID = 'grid grid-cols-4 gap-x-3.5';
/** A lane, the phone's strip and the column heads are the same glass; only the last two blur. */
const GLASS = 'relative bg-linear-to-b from-surface/60 to-surface/35';
const FLOAT = 'bg-linear-to-b from-surface/60 to-surface/40 shadow-live-float backdrop-blur-xl backdrop-saturate-150';

/** A Session as a card. `dense` is the two-line card of the quiet columns; `selected` is the one whose panel is open.
 *  Built, a card that moves to a new column gives one short cue (docs/plans/2026-12-20-live-board.md §3.1); a
 *  frame draws it at rest. */
export function SessionCard({ session, lang = 'zh', dense = false, selected = false }: { session: Sess; lang?: Lang; dense?: boolean; selected?: boolean }) {
  // It has something for the reader: the card says so in one word and leads to the ask. The subject is not
  // repeated here.
  const finds = session.finds && <span className="shrink-0 text-scope-meta font-semibold text-foreground">{t(lang, 'live.card.finds')}</span>;
  if (dense) {
    return (
      <div
        className={clsx(
          'flex flex-col gap-px rounded-xl border px-3 pb-2 pt-1.75',
          selected ? 'border-mint/60 bg-surface/90 shadow-live-card-open' : session.hold ? 'border-surface/95 bg-surface/90 shadow-live-card' : 'border-surface/80 bg-linear-to-b from-surface/45 to-surface/25 shadow-live-card-quiet',
        )}
      >
        <div className="flex min-w-0 items-center gap-2">
          <PhaseMark phase={session.phase} hold={session.hold} lang={lang} />
          <span className={clsx('min-w-0 flex-1 truncate text-scope-row', session.hold ? 'font-semibold' : 'font-medium', session.phase === 'done' ? 'text-foreground/70' : 'text-foreground')}>{session.title}</span>
          {finds}
        </div>
        <span className="truncate pl-4 text-scope-meta text-muted">{session.phase === 'wait' && session.waits ? t(lang, 'live.card.waitFor', { what: session.waits }) : session.line}</span>
      </div>
    );
  }
  return (
    <div className={clsx('flex flex-col gap-1 rounded-xl border bg-surface/90 px-3.25 pb-2.75 pt-2.5', selected ? 'border-mint/60 shadow-live-card-open' : 'border-surface/95 shadow-live-card')}>
      <div className="flex min-w-0 items-start gap-2">
        <PhaseMark phase={session.phase} hold={session.hold} lang={lang} className="mt-1.5" />
        <span className="line-clamp-2 min-w-0 text-scope-lead font-semibold leading-5 text-foreground">{session.title}</span>
        <span className="ml-auto flex h-5 shrink-0 items-center gap-2 text-scope-meta tabular-nums text-muted">
          {finds}
          {session.age}
        </span>
      </div>
      <p className="line-clamp-2 text-pretty text-scope-row leading-snug text-muted">{session.line}</p>
      {session.phase === 'stuck' && session.waits && <p className="text-pretty text-scope-row font-semibold leading-snug text-foreground">{t(lang, 'live.card.stuckOn', { what: session.waits })}</p>}
      {session.parent && (
        <span className="flex min-w-0 items-center gap-1 text-scope-meta text-muted">
          <CornerDownRight className="size-3 shrink-0" />
          <span className="truncate">{t(lang, 'live.card.from', { who: session.parent })}</span>
        </span>
      )}
    </div>
  );
}

const tone = (n: number, phase: Phase) => (n === 0 ? 'text-muted/40' : QUIET.includes(phase) ? 'text-muted' : 'text-foreground');

/** A column's head: its count, its mark and its name. Without `counts` it is the mark and the name alone, and
 *  the name carries the weight: semibold ink where the column holds cards. An empty column steps back as a
 *  whole (lighter weight, soft grey, its mark faded), so a red or warm mark over nothing does not call. */
function ColumnHead({ phase, n, lang, counts }: { phase: Phase; n: number; lang: Lang; counts: boolean }) {
  if (!counts) {
    return (
      <span className={clsx('flex items-center gap-1.75 text-scope-row', n === 0 ? 'font-medium text-muted/60' : 'font-semibold text-foreground')}>
        <PhaseMark phase={phase} lang={lang} className={clsx(n === 0 && 'opacity-35')} />
        {t(lang, `live.phase.${phase}`)}
      </span>
    );
  }
  return (
    <div className="flex items-baseline gap-3">
      <span className={clsx('text-scope-title font-bold tabular-nums leading-none tracking-tight', tone(n, phase))}>{n}</span>
      <span className="flex items-center gap-1.75 text-scope-row font-medium text-muted">
        <PhaseMark phase={phase} lang={lang} />
        {t(lang, `live.phase.${phase}`)}
      </span>
    </div>
  );
}

/** A Bot's lane head: the Bot (its own conversation), its one line, and how many of its asks still want a
 *  reply from the reader (the way to its list). */
export function LaneHead({ lane, lang, compact = false, asks = true }: { lane: Lane; lang: Lang; compact?: boolean; asks?: boolean }) {
  const bot = bots[lane.bot];
  return (
    <div className={clsx('flex min-w-0 items-center', compact ? 'gap-2' : 'gap-2.75')}>
      <BotFace avatar={bot.avatar} name={lane.name} size={compact ? 24 : 28} />
      <b className={clsx('shrink-0 tracking-tight text-foreground', compact ? 'text-scope-row font-semibold' : 'text-base font-bold')}>{lane.name}</b>
      {!compact && <span className="min-w-0 truncate text-scope-row text-muted">{lane.line}</span>}
      {asks && <Asks n={lane.asks} lang={lang} className="ml-auto" />}
    </div>
  );
}

/** What waits on the reader from Sessions in no Bot's lane (a Session of no Bot, the command line): the
 *  board's last lane is this head alone, named instead of faced, with the way to their list. Those Sessions
 *  have no cards here. */
export function OthersHead({ n, lang, compact = false }: { n: number; lang: Lang; compact?: boolean }) {
  return (
    <div className="flex min-w-0 items-center">
      <b className={clsx('shrink-0 font-semibold tracking-tight text-muted', compact ? 'text-scope-row' : 'pl-9.75 text-scope-lead')}>{t(lang, 'live.asks.others')}</b>
      <Asks n={n} lang={lang} className="ml-auto" />
    </div>
  );
}

/** The board on a desktop. `fold` caps the two quiet columns of each lane; the rest is one line (还有 N).
 *  `asks` is off where the page around the board already lists what waits on the reader. `counts` is off
 *  where the board is short enough that every card is in view (the page of one matter): a count there would
 *  only repeat the cards under it. 现场 itself keeps them: its quiet columns fold. `others` is how many asks
 *  in no Bot's lane still want a reply. */
export function Board({ lanes, lang = 'zh', selected, fold = 5, asks = true, counts = true, others = 0 }: { lanes: Lane[]; lang?: Lang; selected?: string; fold?: number; asks?: boolean; counts?: boolean; others?: number }) {
  return (
    <div className="flex flex-col gap-3">
      <div className={clsx(FLOAT, GRID, 'relative z-10 -mx-2 rounded-3xl px-6.5', counts ? 'pb-3.5 pt-3.25' : 'py-3.5')}>
        {PHASES.map((phase) => (
          <ColumnHead key={phase} phase={phase} n={count(lanes, phase)} lang={lang} counts={counts} />
        ))}
      </div>
      {lanes.map((lane) => (
        <section key={lane.bot} className={clsx(GLASS, 'flex flex-col gap-3 rounded-3xl px-4.5 pb-4 pt-3.25 shadow-live-lane')}>
          <LaneHead lane={lane} lang={lang} asks={asks} />
          <div className={GRID}>
            {PHASES.map((phase) => {
              const all = lane.sessions.filter((s) => s.phase === phase);
              const quiet = QUIET.includes(phase);
              const shown = quiet ? all.slice(0, fold) : all;
              return (
                <div key={phase} className="flex min-w-0 flex-col gap-1.75">
                  {shown.map((session) => (
                    <SessionCard key={session.id} session={session} lang={lang} dense={quiet} selected={session.id === selected} />
                  ))}
                  {all.length > shown.length && <span className="px-3.25 pt-px text-scope-meta text-muted">{t(lang, 'live.more', { n: all.length - shown.length })}</span>}
                </div>
              );
            })}
          </div>
        </section>
      ))}
      {others > 0 && (
        <section className={clsx(GLASS, 'rounded-3xl px-4.5 py-3.25 shadow-live-lane')}>
          <OthersHead n={others} lang={lang} />
        </section>
      )}
    </div>
  );
}

/** The handle once the board is open: a small pill of glass floating at the bottom centre. A tap closes the
 *  board; on a phone a drag up pushes it closed. */
export function HandlePill({ lang, className }: { lang: Lang; className?: string }) {
  return (
    <span className={clsx(FLOAT, 'grid h-11 w-34 place-items-center rounded-full', className)}>
      <HandleWords open lang={lang} />
    </span>
  );
}

function PageTitle({ lanes, lang, phone = false }: { lanes: Lane[]; lang: Lang; phone?: boolean }) {
  return (
    <header className={clsx('flex items-baseline gap-2.5', phone && 'px-5.5 pb-3 pt-4')}>
      <h1 className="text-3xl font-bold tracking-tight text-foreground">{t(lang, 'live.title')}</h1>
      <span className="text-scope-lead text-muted">{t(lang, 'live.count', { bots: lanes.length, sessions: total(lanes) })}</span>
    </header>
  );
}

/** The opened board as a desktop page. `panel` is the open card's panel, drawn over the right edge. */
export function LivePage({ lanes, lang = 'zh', selected, panel, others }: { lanes: Lane[]; lang?: Lang; selected?: string; panel?: React.ReactNode; others?: number }) {
  return (
    <div className="relative flex h-full w-full flex-col gap-3.5">
      <PageTitle lanes={lanes} lang={lang} />
      <Board lanes={lanes} lang={lang} selected={selected} others={others} />
      <HandlePill lang={lang} className="absolute -bottom-4 left-1/2 z-20 -translate-x-1/2" />
      {panel && <div className="absolute -bottom-2 -right-2 -top-2 z-30 flex w-104">{panel}</div>}
    </div>
  );
}

/** The phone's strip: the whole board as four counts with their dots (one row of dots per Bot). The picked
 *  column is the raised cell. It stays put while the cards scroll under it. Without `counts` a cell is the
 *  column's name over its dots. */
export function Strip({ lanes, lang, picked, counts = true, className }: { lanes: Lane[]; lang: Lang; picked: Phase; counts?: boolean; className?: string }) {
  return (
    <div className={clsx(FLOAT, 'relative z-10 grid grid-cols-4 gap-0.75 rounded-3xl px-1.5 pb-2 pt-1.5', className)}>
      {PHASES.map((phase) => {
        const n = count(lanes, phase);
        const on = picked === phase;
        return (
          <div key={phase} className={clsx('flex min-w-0 flex-col gap-1.25 rounded-2xl pb-2.25 pt-2', lang === 'en' ? 'px-1.25' : 'px-2', on && 'bg-linear-to-b from-surface to-surface/75 shadow-live-cell')}>
            {counts && <span className={clsx('text-2xl font-bold tabular-nums leading-none tracking-tight', tone(n, phase))}>{n}</span>}
            <span className={clsx('overflow-hidden whitespace-nowrap text-scope-meta', on ? 'font-semibold text-foreground' : 'text-muted')}>{t(lang, `live.phase.${phase}`)}</span>
            <span className="flex flex-col gap-1">
              {lanes.map((lane) => (
                <span key={lane.bot} className="flex min-h-1.5 flex-wrap gap-0.75">
                  {lane.sessions
                    .filter((s) => s.phase === phase)
                    .map((s) => (
                      <PhaseDot key={s.id} phase={phase} hold={s.hold} />
                    ))}
                </span>
              ))}
            </span>
          </div>
        );
      })}
    </div>
  );
}

/** The opened board on a phone: the strip, the picked column under it, the next column showing its edge.
 *  It opens on the first column that has cards (`picked` left out), and returns there when closed.
 *  `embedded` is the same board as one part of a longer page: no title, no handle, as tall as its cards.
 *  `asks` is off where the page around the board already lists what waits on the reader; `counts` is off
 *  where the board is short (see `Board`). */
export function BoardPhone({
  lanes,
  lang = 'zh',
  picked = PHASES.find((phase) => count(lanes, phase) > 0) ?? PHASES[0],
  selected,
  embedded = false,
  asks = true,
  counts = true,
  others = 0,
}: {
  lanes: Lane[];
  lang?: Lang;
  picked?: Phase;
  selected?: string;
  embedded?: boolean;
  asks?: boolean;
  counts?: boolean;
  /** How many asks in no Bot's lane still want a reply: a last head under the column in front. */
  others?: number;
}) {
  const next = PHASES[PHASES.indexOf(picked) + 1];
  // An empty column says so when it is the one in front; as the edge of the next column it stays blank.
  const column = (phase: Phase, front: boolean) => {
    const groups = lanes.map((lane) => ({ lane, sessions: lane.sessions.filter((s) => s.phase === phase) })).filter((group) => group.sessions.length > 0);
    return (
      <div key={phase} className="flex min-w-0 shrink-0 basis-live-column flex-col gap-4">
        {groups.length === 0 && front && <p className="px-1 py-4.5 text-scope-row text-muted">{t(lang, 'live.empty')}</p>}
        {groups.map(({ lane, sessions }) => (
          <section key={lane.bot} className="flex flex-col gap-2">
            <div className="px-0.5 pb-0.5">
              <LaneHead lane={lane} lang={lang} compact asks={asks} />
            </div>
            {sessions.map((session) => (
              <SessionCard key={session.id} session={session} lang={lang} dense={QUIET.includes(phase)} selected={session.id === selected} />
            ))}
          </section>
        ))}
        {front && others > 0 && (
          <div className="px-0.5 pt-0.5">
            <OthersHead n={others} lang={lang} compact />
          </div>
        )}
      </div>
    );
  };
  return (
    <div className={clsx('relative flex flex-col', !embedded && 'h-full')}>
      {!embedded && <PageTitle lanes={lanes} lang={lang} phone />}
      <Strip lanes={lanes} lang={lang} picked={picked} counts={counts} className="mx-2.5" />
      <div className={clsx('flex gap-2.5 overflow-hidden px-4 pt-3.5', !embedded && 'min-h-0 flex-1')}>
        {column(picked, true)}
        {next && column(next, false)}
      </div>
      {!embedded && <HandlePill lang={lang} className="absolute bottom-3.5 left-1/2 z-20 -translate-x-1/2" />}
    </div>
  );
}
