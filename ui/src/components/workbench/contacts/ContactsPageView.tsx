// 通讯录 (Contacts) page view (props only): this Avibe's partners, and under their own heading the friends
// outside it and pending requests (when `letters` is on), on the left, selected card/requests on the right on desktop; on a
// phone the detail replaces the list one level down.
// ui/design: abilities/contacts/book
import { useEffect, useRef, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Ban, BookUser, Mail, UserPlus } from 'lucide-react';
import clsx from 'clsx';

import { BotAvatar } from '@/components/ui/bot-avatar';
import { PageSectionTitle } from '@/components/workbench/PageSectionTitle';
import { WorkbenchPageHeader } from '@/components/workbench/WorkbenchPageHeader';

import type { PartnerListRowModel, WaitsRowModel } from './contactsModel';
import {
  ContactsGroup,
  ContactsListSkeleton,
  ContactsRow,
  ContactsValueRow,
} from './contactsPrimitives';
import {
  monogramInitial,
  type BlockedListRowModel,
  type FriendListRowModel,
} from './friendsModel';

/** A partner on another Avibe of his, in 「我的实例」: one row for each name of each such Avibe. */
export type OwnListRowModel = {
  /** Unique in the list, and what `selectedOutsideKey` names when its card is open. */
  key: string;
  /** How he calls it, or its own name. */
  title: string;
  /** The Avibe it lives on. */
  avibe: string;
  line?: string | null;
  tone?: 'default' | 'warning' | 'failed';
};

export interface ContactsPageViewProps {
  /** Mobile sub-tab strip rendered above the page header when viewing the list. */
  topStrip?: ReactNode;
  /** Subtitle line under the title, or undefined for no line. */
  headerState?: string;
  /** Optional right-aligned header action (「添加」 when `letters` is enabled). */
  headerActions?: ReactNode;
  /** Top 「好友申请 · N」 row when waiting friend requests or proposals exist. */
  requestsRow?: {
    count: number;
    selected?: boolean;
    onOpen: () => void;
  } | null;
  /** Partners of this Avibe in the Workbench's order. */
  partners: readonly PartnerListRowModel[];
  /** 「我的实例」: the partners on his other Avibes, newest dealings first, between this Avibe's and the friends.
   *  Empty: the section is not drawn. */
  ownPartners?: readonly OwnListRowModel[];
  onSelectOwn?: (row: OwnListRowModel) => void;
  /** Outside friends and pending outgoing requests, a kind of their own under 「我的好友」, when `letters` is on. */
  outsideFriends?: readonly FriendListRowModel[];
  /** Blocked request entries shown in a separate grey section 「已拉黑」 when non-empty. */
  blocked?: readonly BlockedListRowModel[];
  /** How one gets a first friend, when `letters` is on and there is none yet: under the last list that is drawn
   *  (then this Avibe's partners). */
  inviteHint?: string | null;
  /** Quiet status line when outside friends could not be read (`letters` on). */
  friendsLoadError?: string | null;
  /** True while the first partner list read is still in flight. */
  partnersLoading?: boolean;
  /** Shown in the place of this Avibe's partners when the roster cannot be read yet, friends or no friends. */
  listError?: string | null;
  /** Bottom "定时和等待" row, or `null` when the reader may not read waits. */
  waitsRow: WaitsRowModel | null;
  /** 「邮件」, the one door to every letter, on top of the page before the people (under 好友申请 when there is
   *  one). Given, the two rows at the bottom are not drawn.
   *  It shows no number: a count beside 「邮件」 would read as new letters, and nothing here knows what is new. */
  mailRow?: ContactsPageViewProps['quietRow'];
  /** Bottom 「陌生人的来信」 row, where this Avibe takes strangers' letters. */
  strangersRow?: ContactsPageViewProps['quietRow'];
  /** Bottom 「垃圾箱」 row (owner with `letters` on and open mailbox or letters in it). */
  quietRow?: {
    value?: string;
    loading?: boolean;
    selected?: boolean;
    onOpen: () => void;
  } | null;
  /** Partner handle highlighted on desktop (the partner open in the right column). */
  selectedHandle: string | null;
  /** Outside friend, sent request, or blocked key (`friend:<id>`, `sent:<id>`, `blocked:<id>`) highlighted on desktop. */
  selectedOutsideKey?: string | null;
  /** On a phone, the detail replaces the list; on desktop, list and detail sit side by side. */
  detailOpen: boolean;
  /** Selected partner/friend/sent/blocked card or requests panel. */
  detail?: ReactNode;
  onSelectPartner?: (handle: string) => void;
  onSelectOutsideFriend?: (row: FriendListRowModel) => void;
  onSelectBlocked?: (id: string) => void;
  onNavigate?: (href: string) => void;
  /** Reports whether a pointer or touch is currently on the partners list so its order holds still. */
  onPartnersPointerHoldChange?: (held: boolean) => void;
}

export function ContactsPageView({
  topStrip,
  headerState,
  headerActions,
  requestsRow = null,
  partners,
  ownPartners = [],
  onSelectOwn,
  outsideFriends = [],
  blocked = [],
  inviteHint = null,
  friendsLoadError = null,
  partnersLoading = false,
  listError = null,
  waitsRow,
  mailRow = null,
  strangersRow = null,
  quietRow = null,
  selectedHandle,
  selectedOutsideKey = null,
  detailOpen,
  detail,
  onSelectPartner,
  onSelectOutsideFriend,
  onSelectBlocked,
  onNavigate,
  onPartnersPointerHoldChange,
}: ContactsPageViewProps) {
  const { t } = useTranslation();
  const mouseInsideRef = useRef(false);
  const touchActiveRef = useRef(false);
  const heldRef = useRef(false);
  const onHoldChangeRef = useRef(onPartnersPointerHoldChange);
  useEffect(() => {
    onHoldChangeRef.current = onPartnersPointerHoldChange;
  }, [onPartnersPointerHoldChange]);

  const syncHold = () => {
    const next = mouseInsideRef.current || touchActiveRef.current;
    if (next !== heldRef.current) {
      heldRef.current = next;
      onHoldChangeRef.current?.(next);
    }
  };

  useEffect(() => {
    // Release touch holds on touchend/touchcancel only: browsers fire pointercancel as
    // soon as a touch becomes a scroll, while the finger is still resting on the list.
    const releaseTouch = () => {
      if (!touchActiveRef.current) return;
      touchActiveRef.current = false;
      syncHold();
    };
    window.addEventListener('touchend', releaseTouch, { passive: true });
    window.addEventListener('touchcancel', releaseTouch, { passive: true });
    return () => {
      window.removeEventListener('touchend', releaseTouch);
      window.removeEventListener('touchcancel', releaseTouch);
      mouseInsideRef.current = false;
      touchActiveRef.current = false;
      if (heldRef.current) {
        heldRef.current = false;
        onHoldChangeRef.current?.(false);
      }
    };
  }, []);

  const hasOutside = outsideFriends.length > 0;
  const hasOwn = ownPartners.length > 0;
  // This Avibe's own list is never empty once it was read (the main partner is always there). So with no
  // partner in hand the section still answers for itself: it is being read, or could not be read. It is not
  // "nobody", and what stands below must not look like the whole page.
  const partnersUnread = partners.length === 0 && (partnersLoading || Boolean(listError));
  const drawHere = partners.length > 0 || partnersUnread || !(hasOutside || hasOwn);
  // A heading where more than one kind is drawn.
  const twoKinds = [partners.length > 0 || partnersUnread, hasOwn, hasOutside].filter(Boolean).length > 1;
  /** What could not be read of the friends, or how one gets a first friend: under the last list that is drawn. */
  const friendsNote = friendsLoadError ? (
    <p role="status" className="px-1 pt-1 text-xs leading-relaxed text-muted">
      {friendsLoadError}
    </p>
  ) : inviteHint ? (
    <p className="px-1 pt-1 text-xs leading-relaxed text-muted">{inviteHint}</p>
  ) : null;

  return (
    <div className="mx-auto flex w-full max-w-6xl flex-col gap-5 py-2 md:max-w-5xl md:gap-6">
      {topStrip && !detailOpen ? topStrip : null}

      {/* The title spans the page; the list and what is open beside it begin level under it (as on 智能). */}
      <div
        data-contacts-title=""
        tabIndex={-1}
        className={clsx('rounded outline-none focus-visible:ring-2 focus-visible:ring-ring', detailOpen && 'max-md:hidden')}
      >
        <WorkbenchPageHeader
          icon={<BookUser className="size-5" />}
          title={t('contacts.title')}
          subtitle={headerState}
          accent="mint"
          actions={headerActions}
        />
      </div>

      <div className="flex flex-col gap-5 md:grid md:grid-cols-2 md:items-start md:gap-10">
        <div className={clsx('flex min-w-0 flex-col gap-5', detailOpen && 'max-md:hidden')}>

          {/* The doors stand before the people, where one sees them on opening the page: 好友申请 when
              somebody waits, then 邮件. */}
          {(requestsRow && requestsRow.count > 0) || mailRow ? (
            <ContactsGroup>
              {requestsRow && requestsRow.count > 0 ? (
                <ContactsValueRow
                  dataDoor="requests"
                  icon={UserPlus}
                  label={t('contacts.mailFriends.requestsRow')}
                  value={String(requestsRow.count)}
                  selected={requestsRow.selected}
                  onClick={requestsRow.onOpen}
                />
              ) : null}
              {mailRow ? (
                <ContactsValueRow
                  dataDoor="mail"
                  icon={Mail}
                  label={t('contacts.mail.title')}
                  selected={mailRow.selected}
                  onClick={mailRow.onOpen}
                />
              ) : null}
            </ContactsGroup>
          ) : null}

          {/* The people, in two kinds: this Avibe's partners, then the friends outside it. A kind with nobody in
              it is not drawn, and where only one is left it has no heading: a list of one kind needs none. */}
          <div
            className="flex flex-col gap-5"
            onPointerEnter={(event) => {
              if (event.pointerType === 'mouse') {
                mouseInsideRef.current = true;
                syncHold();
              }
            }}
            onPointerLeave={(event) => {
              if (event.pointerType === 'mouse') {
                mouseInsideRef.current = false;
                syncHold();
              }
            }}
            onTouchStart={() => {
              touchActiveRef.current = true;
              syncHold();
            }}
          >
            {drawHere ? (
              <section data-contacts-kind="here" className="flex flex-col gap-1.5">
                {twoKinds ? <PageSectionTitle title={t('contacts.partnersHere')} /> : null}
                {partnersLoading && partners.length === 0 ? (
                  <ContactsListSkeleton label={t('common.loading')} />
                ) : listError && partners.length === 0 ? (
                  <div
                    role="status"
                    className="rounded-xl border border-dashed border-border-strong px-4 py-5 text-sm leading-relaxed text-muted"
                  >
                    {listError}
                  </div>
                ) : partners.length > 0 ? (
                  <ContactsGroup>
                    {partners.map((partner) => (
                      <ContactsRow
                        key={partner.handle}
                        dataHandle={partner.handle}
                        lead={
                          <BotAvatar
                            avatar={partner.avatar}
                            name={partner.displayName}
                            size={40}
                            inList
                          />
                        }
                        title={partner.displayName}
                        line={partner.line?.text}
                        tone={partner.line?.tone}
                        selected={selectedHandle === partner.handle}
                        href={partner.href}
                        onSelect={
                          onSelectPartner ? () => onSelectPartner(partner.handle) : undefined
                        }
                        onNavigate={onNavigate}
                      />
                    ))}
                  </ContactsGroup>
                ) : null}
                {hasOutside || hasOwn ? null : friendsNote}
              </section>
            ) : null}

            {hasOwn ? (
              <section data-contacts-kind="own" className="flex flex-col gap-1.5">
                {twoKinds ? <PageSectionTitle title={t('contacts.own.section')} /> : null}
                <ContactsGroup>
                  {ownPartners.map((row) => (
                    <ContactsRow
                      key={row.key}
                      dataHandle={row.key}
                      lead={
                        <span
                          aria-hidden="true"
                          className="grid size-10 shrink-0 place-items-center rounded-full bg-field text-base font-semibold text-muted"
                        >
                          {monogramInitial(row.title)}
                        </span>
                      }
                      title={row.title}
                      aside={row.avibe}
                      line={row.line}
                      tone={row.tone}
                      selected={selectedOutsideKey === row.key}
                      onSelect={onSelectOwn ? () => onSelectOwn(row) : undefined}
                    />
                  ))}
                </ContactsGroup>
                {hasOutside ? null : friendsNote}
              </section>
            ) : null}

            {hasOutside ? (
              <section data-contacts-kind="friends" className="flex flex-col gap-1.5">
                {twoKinds ? <PageSectionTitle title={t('contacts.myFriends')} /> : null}
                <ContactsGroup>
                  {outsideFriends.map((row) => {
                    const key = `${row.kind}:${row.id}`;
                    return (
                      <ContactsRow
                        key={key}
                        dataHandle={key}
                        lead={
                          <span
                            aria-hidden="true"
                            className="grid size-10 shrink-0 place-items-center rounded-full bg-field text-base font-semibold text-muted"
                          >
                            {monogramInitial(row.title)}
                          </span>
                        }
                        title={row.title}
                        aside={row.aside}
                        mono={row.mono}
                        line={row.line}
                        tone={row.tone}
                        selected={selectedOutsideKey === key}
                        onSelect={
                          onSelectOutsideFriend ? () => onSelectOutsideFriend(row) : undefined
                        }
                      />
                    );
                  })}
                </ContactsGroup>
                {friendsNote}
              </section>
            ) : null}
          </div>

          {blocked.length > 0 ? (
            <section className="flex flex-col gap-1.5">
              <PageSectionTitle title={t('contacts.mailFriends.blockedSection')} />
              <ContactsGroup>
                {blocked.map((row) => {
                  const key = `blocked:${row.id}`;
                  return (
                    <ContactsRow
                      key={key}
                      dataHandle={key}
                      lead={
                        <span
                          aria-hidden="true"
                          className="grid size-10 shrink-0 place-items-center rounded-full bg-field text-muted/60"
                        >
                          <Ban className="size-4" />
                        </span>
                      }
                      title={row.title}
                      aside={row.aside}
                      mono={row.mono}
                      dim
                      line={row.line}
                      selected={selectedOutsideKey === key}
                      onSelect={onSelectBlocked ? () => onSelectBlocked(row.id) : undefined}
                    />
                  );
                })}
              </ContactsGroup>
            </section>
          ) : null}

          {waitsRow || (!mailRow && (strangersRow || quietRow)) ? (
            <ContactsGroup>
              {waitsRow ? (
                <ContactsValueRow
                  label={t('contacts.waitsRow.label')}
                  value={waitsRow.value}
                  loading={waitsRow.loading}
                  href={waitsRow.href}
                  onNavigate={onNavigate}
                />
              ) : null}
              {!mailRow && strangersRow ? (
                <ContactsValueRow
                  dataDoor="strangers"
                  label={t('contacts.mailFriends.strangers.title')}
                  value={strangersRow.value}
                  loading={strangersRow.loading}
                  selected={strangersRow.selected}
                  onClick={strangersRow.onOpen}
                />
              ) : null}
              {!mailRow && quietRow ? (
                <ContactsValueRow
                  dataDoor="quiet"
                  label={t('contacts.mailFriends.quiet.rowLabel')}
                  value={quietRow.value}
                  loading={quietRow.loading}
                  selected={quietRow.selected}
                  onClick={quietRow.onOpen}
                />
              ) : null}
            </ContactsGroup>
          ) : null}
        </div>

        {detail ? (
          <aside className={clsx('min-w-0', !detailOpen && 'max-md:hidden')}>
            {detail}
          </aside>
        ) : null}
      </div>
    </div>
  );
}
