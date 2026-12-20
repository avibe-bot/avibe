// 找你, the list: what waits on the reader, one Bot's or everyone's. Each row is a message with an envelope.
// The rows are grouped by how pressing their author said they are, and each group is named once: 停着等 (the
// author's work has stopped), 今天, 不急; then the ones only worth a look (看一眼); last, the ones the reader has
// replied to and the author has not closed (你回过).
// A row: the subject, who raised it and when, the buttons the message itself carries, and a way to clear it.
// It opens the message. Only the author and the reader close a row, so a replied one stays, with the fact
// 「你 … 回过」. After a row is cleared the list's foot says so and offers 撤销. The foot is where the list says
// what just happened: a tap, a clear or an undo that did not go through is one line there too.
// On a desktop the buttons sit beside the words; more than two, or long labels, go under them as on a phone.
// It opens from 「还有 N 件」 on a Bot's strip in the summary, from 「N 件找你」 on its lane head on the board,
// and from the small entry above a conversation's composer: a popover on a desktop, a bottom sheet on a
// phone. Both shells are the shipped ones (the popover's surface, the menu sheet over the dialog scrim), so
// neither blurs anything of its own. On the page of one matter the same list sits in the page.
// A request to the Vault that waits for the reader is a row here too, in 停着等: its subject is the request,
// its time is when it expires, its one button opens the shipped approval dialog (a fingerprint when approving
// takes the Passkey), and it has no ×: only approving, denying or expiry end it. Props only.
import { ArrowUpRight, ChevronDown, ChevronUp, Fingerprint, X } from 'lucide-react';
import clsx from 'clsx';

import { Button } from '@/components/ui/button';
import { BotFace } from '@/components/workbench/bots/BotFace';

import { type Ask, stacked, type Tier, tierOf, TIERS } from './asks';
import { type BotKey, bots } from './cases';
import { type CopyKey, type Lang, t } from './copy';
import { WarmDot, WhenMark } from './marks';
import { Subject } from './subject';

const NAME: Record<Tier, CopyKey> = { blocked: 'live.when.blocked', today: 'live.when.today', whenever: 'live.when.whenever', read: 'live.tier.read', answered: 'live.tier.answered' };
/** The two groups that press carry their mark and ink; the rest step back. */
const PRESSING: Tier[] = ['blocked', 'today'];

function Row({ ask, tier, who, lang, phone }: { ask: Ask; tier: Tier; who: string; lang: Lang; phone: boolean }) {
  const subject = (
    <span className={clsx('line-clamp-2 leading-snug', phone ? 'text-scope-heading' : 'text-scope-lead', tier === 'answered' ? 'font-medium text-muted' : tier === 'read' ? 'font-medium text-foreground' : 'font-semibold text-foreground')}>
      <Subject ask={ask} lang={lang} />
    </span>
  );
  const fact = ask.answered && (ask.answered.text ? t(lang, 'live.asks.youRepliedWith', { at: ask.answered.at, text: ask.answered.text }) : t(lang, 'live.asks.youReplied', { at: ask.answered.at }));
  const meta = (
    <span className={clsx('flex flex-wrap items-center gap-x-1.5 text-muted', phone ? 'text-scope-sentence' : 'text-scope-body')}>
      {fact && <b className="font-semibold text-foreground">{fact}</b>}
      {fact && who && <span aria-hidden>·</span>}
      {who && <span>{who}</span>}
      {!fact && who && <span aria-hidden>·</span>}
      {!fact && <span>{ask.vault ? t(lang, 'live.asks.expires', { left: ask.vault.left }) : ask.age}</span>}
    </span>
  );
  // The buttons go under the words on a phone, and on a desktop when they would not fit beside them.
  const under = phone || (!ask.vault && stacked(ask.buttons));
  const buttons = ask.vault ? (
    <span className="flex shrink-0">
      <Button type="button" size="sm" variant="secondary">
        {ask.vault.passkey && <Fingerprint />}
        {t(lang, ask.vault.type === 'provision' ? 'live.vault.provide' : 'live.vault.review')}
      </Button>
    </span>
  ) : (
    ask.buttons &&
    !ask.answered && (
      <span className={clsx('flex gap-1.5', under ? 'min-w-0 flex-wrap' : 'shrink-0')}>
        {ask.buttons.map((label) => (
          <Button key={label} type="button" size="sm" variant="secondary">
            {label}
          </Button>
        ))}
      </span>
    )
  );
  // A request to the Vault cannot be cleared; its place stays empty, so the buttons of a list line up.
  const clear = ask.vault ? (
    <span aria-hidden className="size-7.5 shrink-0" />
  ) : (
    <span role="img" aria-label={t(lang, 'live.asks.clear')} className="grid size-7.5 shrink-0 place-items-center rounded-full text-muted/70">
      <X className="size-4" />
    </span>
  );
  if (under) {
    return (
      <div className={clsx('flex flex-col gap-2', phone ? 'pb-3 pl-5 pr-2.5 pt-2.5' : 'py-2.5 pr-2.5')}>
        <div className={clsx('flex items-start', phone ? 'gap-1' : 'gap-2')}>
          <div className="flex min-w-0 flex-1 flex-col gap-0.5">
            {subject}
            {meta}
          </div>
          {clear}
        </div>
        {buttons}
      </div>
    );
  }
  return (
    <div className="flex min-h-13.5 items-center gap-2 py-2 pr-2.5">
      <div className="flex min-w-0 flex-1 flex-col gap-0.5">
        {subject}
        {meta}
      </div>
      {buttons}
      {clear}
    </div>
  );
}

export function AsksList({
  asks,
  of,
  names = {},
  cleared,
  failed,
  toBoard = false,
  lang = 'zh',
  phone = false,
  className,
}: {
  /** What is listed, most pressing first. */
  asks: Ask[];
  /** One Bot's list: its face and name lead the head, and a row names only the Session that raised it. */
  of?: { bot: BotKey; name: string };
  /** Everyone's list (no `of`): each Bot's name, so a row can say whose it is. */
  names?: Partial<Record<BotKey, string>>;
  /** The subject of a row the reader has just cleared: the foot offers to put it back. */
  cleared?: string;
  /** The reader's last tap, clear or undo did not go through: the foot says which, above the undo line. */
  failed?: 'answer' | 'dismiss' | 'undo';
  /** In a conversation and on the page of one matter, the list links to the board. */
  toBoard?: boolean;
  lang?: Lang;
  /** A phone names a group on a line above its rows; a desktop in a gutter beside them (wider in English:
   *  "Worth a look" is the longest name). */
  phone?: boolean;
  className?: string;
}) {
  const groups = TIERS.map((tier) => ({ tier, rows: asks.filter((ask) => tierOf(ask) === tier) })).filter((group) => group.rows.length > 0);
  const who = (ask: Ask) => [of || ask.bot === null ? null : (names[ask.bot] ?? null), ask.by ?? null].filter(Boolean).join(' › ');
  return (
    <div className={clsx('flex min-h-0 flex-col', className)}>
      <header className={clsx('flex shrink-0 items-center gap-2.5 pb-3 pt-4', phone ? 'px-5' : 'px-5.5')}>
        {of && <BotFace avatar={bots[of.bot].avatar} name={of.name} size={24} />}
        <h2 className="text-base font-bold tracking-tight text-foreground">{of ? t(lang, 'live.asks.of', { name: of.name }) : t(lang, 'live.asks.title')}</h2>
        {toBoard && (
          <span className="ml-auto inline-flex items-center gap-1 text-scope-body font-medium text-cyan-ink">
            {t(lang, 'live.asks.toBoard')}
            <ArrowUpRight className="size-3.5" />
          </span>
        )}
      </header>
      {/* The rows scroll under the head; the head and the foot stay. */}
      <div className="flex min-h-0 flex-col overflow-y-auto overscroll-contain">
        {groups.length === 0 && <p className={clsx('pb-6 text-scope-lead text-muted', phone ? 'px-5' : 'px-5.5')}>{t(lang, 'live.clear')}</p>}
        {groups.map(({ tier, rows }) => (
          <section key={tier} className={clsx('flex border-t border-border', phone && 'flex-col')}>
            <h3 className={clsx('flex shrink-0 items-center gap-1.75 whitespace-nowrap text-scope-sentence leading-5', PRESSING.includes(tier) ? 'font-semibold text-foreground' : 'font-medium text-muted', phone ? 'px-5 pt-3.5' : clsx('self-start pl-5.5 pt-4', lang === 'en' ? 'w-30' : 'w-23'))}>
              {(tier === 'blocked' || tier === 'today') && <WhenMark when={tier} lang={lang} />}
              {t(lang, NAME[tier])}
            </h3>
            <div className="flex min-w-0 flex-1 flex-col divide-y divide-border/70">
              {rows.map((ask) => (
                <Row key={ask.id} ask={ask} tier={tier} who={who(ask)} lang={lang} phone={phone} />
              ))}
            </div>
          </section>
        ))}
      </div>
      {failed && (
        <div role="alert" className={clsx('shrink-0 border-t border-border py-2.5 text-scope-row text-destructive-ink', phone ? 'px-5' : 'px-5.5')}>
          {t(lang, `live.asks.failed.${failed}`)}
        </div>
      )}
      {cleared && (
        <div className={clsx('flex shrink-0 items-center gap-3 border-t border-border py-3 text-scope-row text-muted', phone ? 'px-5' : 'px-5.5')}>
          <span className="min-w-0 truncate">{t(lang, 'live.asks.cleared', { subject: cleared })}</span>
          <span className="ml-auto shrink-0 font-semibold text-foreground">{t(lang, 'live.asks.undo')}</span>
        </div>
      )}
    </div>
  );
}

/** The small way in above a conversation's composer: how much waits on the reader here. Absent when nothing
 *  does. The warm dot leads it only when one of those asks has its author stopped (`hold`). */
export function AsksEntry({ n, hold = false, open = false, lang = 'zh' }: { n: number; hold?: boolean; open?: boolean; lang?: Lang }) {
  return (
    <span className={clsx('inline-flex items-center gap-2 self-start rounded-full border border-edge px-3 py-1.5 text-scope-body font-semibold text-foreground backdrop-blur-xl', open ? 'bg-surface shadow-elevation-2' : 'bg-surface/80 shadow-elevation-1')}>
      {hold && <WarmDot />}
      {t(lang, 'live.asks', { n })}
      {open ? <ChevronDown className="size-3.5 text-muted" /> : <ChevronUp className="size-3.5 text-muted" />}
    </span>
  );
}

/** The list on a desktop: the shipped popover surface, under whatever opened it. */
export function AsksPopover({ children, className }: { children: React.ReactNode; className?: string }) {
  return <div className={clsx('flex w-xl flex-col overflow-hidden rounded-2xl border border-edge bg-popover shadow-elevation-2', className)}>{children}</div>;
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
