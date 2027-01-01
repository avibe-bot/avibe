// A partner's card (props only): who it is, what it is doing, what may interrupt it (when supported),
// what it waits on, and running Sessions it started.
// ui/design: abilities/contacts/partner-card
import { Fragment, useEffect, useRef, useState, type ReactNode } from 'react';
import { clsx } from 'clsx';
import { useTranslation } from 'react-i18next';
import { ChevronLeft, Ellipsis, Hourglass, Mail, MessageSquare, Plus, SlidersHorizontal } from 'lucide-react';

import { BotAvatar } from '@/components/ui/bot-avatar';
import { Button } from '@/components/ui/button';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { ConversationRowBody } from '@/components/workbench/ConversationRowContent';
import { PageSectionTitle } from '@/components/workbench/PageSectionTitle';
import { RowSign } from '@/components/workbench/topics/RowSign';
import type { BotCardWait } from '@/lib/apiClient/types';
import { CONVERSATION_ROW_SURFACE_CLASS, formatRowSummary } from '@/lib/conversationRowSummary';
import { formatRelativeTime } from '@/lib/relativeTime';
import { useSeenChat } from '@/lib/seenChats';
import type { TopicRowData } from '@/lib/topicList/types';
import type { PartnerTopicsState } from '@/lib/topicList/usePartnerTopics';

import { ContactAvatar } from './ContactAvatar';
import { CardLabels } from './ContactLabels';
import type { PartnerCardMatter, PartnerCardMattersModel, PartnerCardModel, PartnerCardNextRow, PartnerCardOwnLine } from './contactsModel';
import {
  CARD_BUTTON,
  CARD_MENU_ITEM,
  ContactsActionLink,
  ContactsGroup,
  ContactsMoreRow,
  ContactsRow,
  ContactsValueRow,
  PartnerCardBodySkeleton,
} from './contactsPrimitives';
import type { PartnerDealingRowModel } from './friendsModel';

export interface PartnerCardViewProps {
  /** His labels for this partner, under the name; `onEditLabels` opens their sheet. */
  labels?: readonly string[];
  onEditLabels?: () => void;
  /** Resolved partner card model; `null` while the partner itself is still loading or not found. */
  model: PartnerCardModel | null;
  /** True while the first card read for this partner is in flight. */
  loading?: boolean;
  /** Non-null when a re-read failed; displayed small under the existing card content. */
  error?: string | null;
  /** True when the server confirmed this partner does not exist (404 / bot_not_found). */
  notFound?: boolean;
  /** Phone back control ("< 通讯录"). Omitted on desktop split view. */
  onBack?: () => void;
  backLabel?: string;
  /** SPA navigator for links (打开对话, 它的设置, 全部 N 件, 正在跑的会话). */
  onNavigate?: (href: string) => void;
  /** Renders one wait row from P3 (`workbench/waits/`). Omitted until P3's row is wired in. */
  renderWaitRow?: (wait: BotCardWait) => ReactNode;
  /** Reserved slot for the 「邮箱」 section; renders nothing when absent. */
  emailSlot?: ReactNode;
  /** Outside friends that have exchanged letters with this partner (`在和谁来往`), newest first. */
  dealings?: readonly PartnerDealingRowModel[];
  /** Called when the user clicks a dealing row to open that friend's card. */
  onSelectDealingFriend?: (friendId: string) => void;
  /** Opens 「邮件」 narrowed to this partner: every letter it got or wrote. */
  onOpenAllLetters?: () => void;
  /** Where a new topic with this partner begins (`newTopicPath`), where topics are on. */
  newTopicHref?: string | null;
  /** The open topics with this partner, newest words first. Null where topics are off. Nothing is drawn while
   *  there is no row, unless the read failed: then the section says so, once, with a way to try again. */
  topics?: PartnerTopicsState | null;
}

/** One topic with this partner: the two lines of the topic list's row, without a face (the card's head has it). */
function PartnerTopicRow({ topic, unread, onNavigate }: { topic: TopicRowData; unread: number; onNavigate?: (href: string) => void }) {
  const { t } = useTranslation();
  const seen = useSeenChat(topic.id);
  return (
    <ContactsActionLink
      href={`/chat/${encodeURIComponent(topic.id)}`}
      onNavigate={onNavigate}
      className={`${CONVERSATION_ROW_SURFACE_CLASS} w-full focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring`}
    >
      <span className="contents" data-partner-topic={topic.id}>
        <ConversationRowBody
          face={null}
          title={
            <span className="min-w-0 flex-1 truncate text-scope-row font-medium leading-5 text-foreground">
              {topic.title?.trim() || t('workbench.untitledSession')}
            </span>
          }
          line1End={<RowSign count={unread} seen={seen} />}
          summary={formatRowSummary(topic.sentence, t)}
          time={
            <span className="shrink-0 text-scope-meta leading-4 text-muted tabular-nums">
              {formatRelativeTime(topic.sorted_at, t)}
            </span>
          }
        />
      </span>
    </ContactsActionLink>
  );
}

/** One thing it has in hand, as a topic's row on this card. It has no page of its own: the row opens in place, for a line is
 *  often longer than a phone is wide. */
function MatterRow({ matter }: { matter: PartnerCardMatter }) {
  const [open, setOpen] = useState(false);
  const when = matter.when ? (
    <span className="shrink-0 text-scope-meta leading-4 text-muted tabular-nums">{matter.when}</span>
  ) : null;
  const closed = Boolean(matter.line) && !open;
  const body = (
    <ConversationRowBody
      face={null}
      title={
        <span className={clsx('min-w-0 flex-1 text-scope-row font-medium leading-5 text-foreground', open ? 'break-words' : 'truncate')}>
          {matter.name}
        </span>
      }
      line1End={closed ? null : when}
      summary={closed ? matter.line : null}
      time={closed ? when : null}
    />
  );
  if (!matter.line) return <div className="flex min-w-0 px-3 py-2">{body}</div>;
  return (
    <button
      type="button"
      aria-expanded={open}
      onClick={() => setOpen(!open)}
      className="press press-surface flex w-full min-w-0 flex-col rounded-lg px-3 py-2 text-left transition-colors hover:bg-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <span className="flex w-full min-w-0">{body}</span>
      {open ? <span className="break-words text-scope-body leading-5 text-muted">{matter.line}</span> : null}
    </button>
  );
}

/** One thing it waits for by name, as a row of its Tasks and Watches. It opens in place to what the partner wrote to itself for
 *  then; where it waits for the user, that leads to the message he has to answer. */
function NextRow({ row, onNavigate }: { row: PartnerCardNextRow; onNavigate?: (href: string) => void }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const Icon = row.answerHref ? MessageSquare : Hourglass;
  return (
    <div data-partner-next="" className="transition-colors hover:bg-foreground/[0.03]">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
        className="flex w-full min-w-0 items-center gap-3 px-3.5 py-2.5 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
      >
        <Icon aria-hidden="true" className="size-5 shrink-0 text-muted" />
        <span className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className={clsx('min-w-0 text-sm text-foreground', open ? 'break-words' : 'truncate')}>{row.name}</span>
          <span className={clsx('min-w-0 text-xs text-muted', open ? 'break-words' : 'truncate')}>{row.line}</span>
        </span>
      </button>
      {open ? (
        <div className="flex flex-col items-start gap-2 pb-3 pl-[2.875rem] pr-3.5">
          <p className="whitespace-pre-wrap break-words text-sm leading-relaxed text-foreground">{row.message}</p>
          {row.answerHref ? (
            <Button variant="secondary" size="xs" asChild>
              <ContactsActionLink href={row.answerHref} onNavigate={onNavigate}>{t('contacts.card.nextGo')}</ContactsActionLink>
            </Button>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

/** What it has in hand, five at once. Keyed by the partner, so another one's card begins closed. */
function MattersList({ matters }: { matters: PartnerCardMattersModel }) {
  const { t } = useTranslation();
  const [all, setAll] = useState(false);
  const firstNew = useRef<HTMLLIElement>(null);
  useEffect(() => {
    // The button that had the focus is gone.
    if (all) firstNew.current?.focus();
  }, [all]);
  // By its name: with new words a matter moves to the top, and a row that is open stays open while others pass it.
  const seen = new Map<string, number>();
  const keyOf = (name: string) => {
    const nth = seen.get(name) ?? 0;
    seen.set(name, nth + 1);
    return nth ? `${name}\n${nth}` : name;
  };
  return (
    <div className="rounded-xl border border-edge bg-surface px-2 py-2 shadow-elevation-0">
      <ul className="flex flex-col gap-0.5">
        {matters.items.slice(0, all ? undefined : matters.shown).map((matter, index) => (
          <li
            key={keyOf(matter.name)}
            data-partner-matter=""
            {...(index === matters.shown ? { ref: firstNew, tabIndex: -1, className: 'outline-none' } : {})}
          >
            <MatterRow matter={matter} />
          </li>
        ))}
      </ul>
      {!all && matters.items.length > matters.shown ? (
        <button
          type="button"
          data-partner-matters-all=""
          onClick={() => setAll(true)}
          className="press press-surface mt-0.5 w-full rounded-lg px-3 py-2 text-left text-xs font-medium text-muted transition-colors hover:bg-wash hover:text-foreground"
        >
          {t('contacts.card.allWaits', { count: matters.items.length })}
        </button>
      ) : null}
    </div>
  );
}

/** A partner's own words, plain text only (no Markdown, no links), with optional relative timestamp. */
function OwnBlock({ own }: { own: PartnerCardOwnLine }) {
  const { t } = useTranslation();
  return (
    <div className="flex flex-col gap-1.5 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0">
      <p className="whitespace-pre-wrap break-words text-base leading-relaxed text-foreground md:text-sm">
        {own.text}
      </p>
      <span className="text-xs text-muted">
        {own.when
          ? t('contacts.card.writtenByItselfWithTime', { time: own.when })
          : t('contacts.card.writtenByItself')}
      </span>
    </div>
  );
}

export function PartnerCardView({
  labels = [],
  onEditLabels,
  model,
  loading = false,
  error = null,
  notFound = false,
  onBack,
  backLabel,
  onNavigate,
  renderWaitRow,
  emailSlot,
  dealings = [],
  onSelectDealingFriend,
  onOpenAllLetters,
  newTopicHref = null,
  topics = null,
}: PartnerCardViewProps) {
  const { t } = useTranslation();
  // Whose menu is open: another partner's card begins with its menu closed.
  const [menuOpenFor, setMenuOpenFor] = useState<string | null>(null);

  if (notFound || !model) {
    return (
      <div className="flex w-full flex-col gap-5">
        {onBack ? <PhoneCardBackButton onBack={onBack} label={backLabel} /> : null}
        {!notFound && loading ? (
          <PartnerCardBodySkeleton label={t('common.loading')} />
        ) : (
          <div className="rounded-xl border border-dashed border-border-strong px-4 py-5 text-sm leading-relaxed text-muted">
            {notFound ? t('contacts.card.notFound') : error ?? t('contacts.card.notFound')}
          </div>
        )}
      </div>
    );
  }

  const showWaits = Boolean(model.waits && model.waits.items.length > 0 && renderWaitRow);

  return (
    <div className="flex w-full flex-col gap-5">
      {onBack ? <PhoneCardBackButton onBack={onBack} label={backLabel} /> : null}

      {model.failedTurn ? (
        <div className="flex flex-col gap-2.5 rounded-xl border border-pink/40 bg-surface px-4 py-3.5 shadow-elevation-0">
          <p
            role="alert"
            className="whitespace-pre-wrap break-words text-sm leading-relaxed text-destructive-ink"
          >
            {model.failedTurn.message}
          </p>
          <div className="flex items-center justify-between gap-2">
            {model.failedTurn.when ? (
              <span className="text-xs text-muted">{model.failedTurn.when}</span>
            ) : (
              <span />
            )}
            <Button variant="secondary" size="xs" asChild>
              <ContactsActionLink href={model.conversationHref} onNavigate={onNavigate}>
                {t('contacts.card.openConversation')}
              </ContactsActionLink>
            </Button>
          </div>
        </div>
      ) : null}

      {/* Beside the list (md and up) the card has the list's sizes: a face of 40, a name of 16, a line of 12. */}
      <div className="flex items-center gap-3.5 md:gap-3">
        <span className="shrink-0 md:hidden">
          <BotAvatar avatar={model.avatar} name={model.displayName} size={56} />
        </span>
        <span className="shrink-0 max-md:hidden">
          <BotAvatar avatar={model.avatar} name={model.displayName} size={40} />
        </span>
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <h2 className="truncate text-xl font-bold leading-tight text-foreground md:text-base md:font-semibold">
            {model.displayName}
          </h2>
          {model.role ? (
            <span className="text-sm leading-relaxed text-muted md:text-xs">{model.role}</span>
          ) : null}
          <CardLabels labels={labels} onEdit={onEditLabels} />
        </div>
        {model.settingsHref ? (
          // The rare act: behind ⋯ at the right end of the head, as on a friend's card. Under the head stands
          // what one does often.
          <Popover
            open={menuOpenFor === model.handle}
            onOpenChange={(next) => setMenuOpenFor(next ? model.handle : null)}
          >
            <PopoverTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                data-partner-menu=""
                aria-label={t('contacts.mailFriends.card.moreActions')}
                className="size-8 shrink-0 text-muted"
              >
                <Ellipsis aria-hidden="true" className="size-4" />
              </Button>
            </PopoverTrigger>
            <PopoverContent align="end" className="w-[200px] p-1">
              <div role="group" aria-label={t('contacts.mailFriends.card.moreActions')} className="flex flex-col">
                <Button variant="ghost" size="sm" className={`${CARD_MENU_ITEM} text-foreground hover:bg-wash`} asChild>
                  <ContactsActionLink
                    href={model.settingsHref}
                    onNavigate={onNavigate}
                    onClick={() => setMenuOpenFor(null)}
                  >
                    <SlidersHorizontal aria-hidden="true" className="size-3.5 shrink-0 text-muted" />
                    {t('contacts.card.settings')}
                  </ContactsActionLink>
                </Button>
              </div>
            </PopoverContent>
          </Popover>
        ) : null}
      </div>

      <div className="flex flex-wrap gap-2">
        <Button variant="secondary" size="sm" className={CARD_BUTTON} asChild>
          <ContactsActionLink href={model.conversationHref} onNavigate={onNavigate}>
            <MessageSquare aria-hidden="true" />
            {t('contacts.card.openConversation')}
          </ContactsActionLink>
        </Button>
        {newTopicHref ? (
          <Button variant="secondary" size="sm" className={CARD_BUTTON} asChild>
            <ContactsActionLink href={newTopicHref} onNavigate={onNavigate}>
              <Plus aria-hidden="true" />
              {t('topics.new.title')}
            </ContactsActionLink>
          </Button>
        ) : null}
        {onOpenAllLetters ? (
          <Button type="button" variant="secondary" size="sm" className={CARD_BUTTON} onClick={onOpenAllLetters}>
            <Mail aria-hidden="true" />
            {t('contacts.mail.title')}
          </Button>
        ) : null}
      </div>

      {loading ? <PartnerCardBodySkeleton label={t('common.loading')} /> : null}

      {model.doing ? (
        <section className="flex flex-col gap-1.5">
          <PageSectionTitle title={t('contacts.card.doing')} />
          <OwnBlock own={model.doing} />
        </section>
      ) : null}

      {model.matters ? (
        <section data-partner-matters="" className="flex flex-col gap-1.5">
          <PageSectionTitle title={t('contacts.card.doing')} />
          <MattersList key={model.handle} matters={model.matters} />
        </section>
      ) : null}

      {/* What one comes for beside the letters: the topics with it, in the list's own rows. */}
      {topics && topics.rows.length > 0 ? (
        <section data-partner-topics="" className="flex flex-col gap-1.5">
          <PageSectionTitle title={t('topics.title')} />
          <div className="overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
            <div className="flex flex-col gap-0.5 px-2 py-2">
              {topics.rows.map((topic) => (
                <PartnerTopicRow key={topic.id} topic={topic} unread={topics.unreadOf(topic.id)} onNavigate={onNavigate} />
              ))}
              {topics.hasMore ? (
                <button
                  type="button"
                  data-partner-topics-more=""
                  disabled={topics.loadingMore}
                  onClick={topics.onLoadMore}
                  className="press press-surface mt-0.5 rounded-lg px-3 py-2 text-left text-xs font-medium text-muted transition-colors hover:bg-wash hover:text-foreground disabled:opacity-60"
                >
                  {topics.loadingMore ? t('common.loading') : t('projects.loadMore')}
                </button>
              ) : null}
            </div>
          </div>
        </section>
      ) : topics?.error ? (
        <section data-partner-topics="" className="flex flex-col gap-1.5">
          <PageSectionTitle title={t('topics.title')} />
          <div
            role="status"
            className="flex items-center justify-between gap-3 rounded-xl border border-dashed border-border-strong px-4 py-3 text-sm leading-relaxed text-muted"
          >
            {t('waits.loadErrorInitial')}
            <Button
              type="button"
              variant="ghost"
              size="xs"
              disabled={topics.retrying}
              className="shrink-0 text-foreground"
              onClick={topics.onRetry}
            >
              {t('common.retry')}
            </Button>
          </div>
        </section>
      ) : null}

      {model.interrupt ? (
        <section className="flex flex-col gap-1.5">
          <PageSectionTitle title={t('contacts.card.interrupt')} />
          {model.interrupt.kind === 'written' ? (
            <>
              <OwnBlock own={model.interrupt} />
              <p className="px-1 pt-0.5 text-xs leading-relaxed text-muted">
                {t('contacts.card.interruptHint')}
              </p>
            </>
          ) : (
            <div className="rounded-xl border border-dashed border-border-strong px-4 py-4 text-sm leading-relaxed text-muted">
              {t('contacts.card.interruptEmpty')}
            </div>
          )}
        </section>
      ) : null}

      {emailSlot ?? null}

      {showWaits || model.next.length > 0 ? (
        <section className="flex flex-col gap-1.5">
          <PageSectionTitle title={t('contacts.card.waits')} />
          <ContactsGroup>
            {model.next.map((row) => (
              <NextRow key={`${model.handle}:${row.name}`} row={row} onNavigate={onNavigate} />
            ))}
            {showWaits
              ? model.waits!.items.map((wait) => (
                  <Fragment key={`${wait.kind}:${wait.id}`}>{renderWaitRow!(wait)}</Fragment>
                ))
              : null}
            {/* How many stand behind it: the page has the Tasks and Watches, and the rows above are all here. */}
            {showWaits && model.waits && model.waits.total > model.waits.items.length ? (
              <ContactsMoreRow href={model.waits.allHref} onNavigate={onNavigate}>
                {t('contacts.card.allWaits', { count: model.waits.total })}
              </ContactsMoreRow>
            ) : null}
          </ContactsGroup>
        </section>
      ) : null}

      {dealings.length > 0 ? (
        <section className="flex flex-col gap-1.5">
          <PageSectionTitle title={t('contacts.card.dealings')} />
          <ContactsGroup>
            {dealings.map((item) => (
              <ContactsRow
                key={item.friendId}
                dataHandle={`partner-dealing:${item.friendId}`}
                lead={<ContactAvatar name={item.name} address={item.address} avatar={item.avatar} size={40} inList />}
                title={item.name}
                mono={item.mono}
                line={item.line}
                onSelect={
                  onSelectDealingFriend ? () => onSelectDealingFriend(item.friendId) : undefined
                }
              />
            ))}
            {model.running ? (
              <ContactsValueRow
                label={t('contacts.card.runningSessions')}
                value={String(model.running.count)}
                href={model.running.href}
                onNavigate={onNavigate}
              />
            ) : null}
          </ContactsGroup>
        </section>
      ) : model.running ? (
        <ContactsGroup>
          <ContactsValueRow
            label={t('contacts.card.runningSessions')}
            value={String(model.running.count)}
            href={model.running.href}
            onNavigate={onNavigate}
          />
        </ContactsGroup>
      ) : null}

      {error ? (
        <p role="status" className="px-1 text-xs leading-relaxed text-muted">
          {error}
        </p>
      ) : null}
    </div>
  );
}

function PhoneCardBackButton({ onBack, label }: { onBack: () => void; label?: string }) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      data-card-back=""
      onClick={onBack}
      className="-ml-1.5 inline-flex items-center gap-1 self-start rounded-lg px-1.5 py-1 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground"
    >
      <ChevronLeft aria-hidden="true" className="size-4 shrink-0" />
      <span>{label ?? t('contacts.title')}</span>
    </button>
  );
}
