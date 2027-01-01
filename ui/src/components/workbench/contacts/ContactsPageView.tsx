// 通讯录 (Contacts) page view (props only): this Avibe's partners, and under their own headings those on his other Avibes and his
// contacts outside (when `letters` is on), on the left, the selected card on the right on desktop; on a phone the detail replaces the
// list one level down.
// ui/design: abilities/contacts/book
import { useEffect, useRef, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Ban, BookUser, Mail } from 'lucide-react';

import { BotAvatar } from '@/components/ui/bot-avatar';
import { PageSectionTitle } from '@/components/workbench/PageSectionTitle';
import { WorkbenchPageHeader } from '@/components/workbench/WorkbenchPageHeader';
import { WorkbenchSplitShell } from '@/components/workbench/WorkbenchSplitShell';

import { ContactAvatar } from './ContactAvatar';
import { LabelStrip } from './ContactLabels';
import type { PartnerListRowModel, WaitsRowModel } from './contactsModel';
import {
  ContactsGroup,
  ContactsListSkeleton,
  ContactsRow,
  ContactsValueRow,
} from './contactsPrimitives';
import {
  type BlockedListRowModel,
  type FriendListRowModel,
  type OwnListRowModel,
} from './friendsModel';

export type { OwnListRowModel };

export interface ContactsPageViewProps {
  /** Mobile sub-tab strip rendered above the page header when viewing the list. */
  topStrip?: ReactNode;
  /** Subtitle line under the title, or undefined for no line. */
  headerState?: string;
  /** Optional right-aligned header action (「添加」 when `letters` is enabled). */
  headerActions?: ReactNode;
  /** His labels. `of`: those of each row (a partner's handle, an own partner's key,
   *  `friend:<id>`); `all`: every one in use, in the order he made them; `selected`: the one the people are
   *  narrowed to. */
  labels?: {
    of: Readonly<Record<string, readonly string[]>>;
    all: readonly string[];
    selected: string | null;
    onSelect: (label: string | null) => void;
  } | null;
  /** Partners of this Avibe in the Workbench's order. */
  partners: readonly PartnerListRowModel[];
  /** 「我的实例」: the partners on his other Avibes, newest dealings first, between this Avibe's and the friends.
   *  Empty: the section is not drawn. */
  ownPartners?: readonly OwnListRowModel[];
  /** Avibes in his account that wait for 「是我的 / 不是我的」: the first rows of 「我的实例」. */
  ownQuestions?: ReactNode;
  onSelectOwn?: (row: OwnListRowModel) => void;
  /** True when the reader is the instance Owner (Manager reads the owner's other Avibes section read-only). */
  isOwner?: boolean;
  /** Whom he has added, a kind of their own under 「联系人」, when `letters` is on. */
  outsideFriends?: readonly FriendListRowModel[];
  /** Whom his partners propose: the first rows of 「联系人」. */
  proposals?: ReactNode;
  /** Blocked request entries shown in a separate grey section 「已拉黑」 when non-empty. */
  blocked?: readonly BlockedListRowModel[];
  /** How one gets a first contact, when `letters` is on and there is none yet: under the last list that is drawn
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
  /** 「邮件」, the one door to every letter, on top of the page before the people. Given, the two rows at the bottom are not drawn.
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
  /** Contact or blocked key (`friend:<id>`, `blocked:<id>`) highlighted on desktop. */
  selectedOutsideKey?: string | null;
  /** On a phone, the detail replaces the list; on desktop, list and detail sit side by side. */
  detailOpen: boolean;
  /** The card of whoever is selected. */
  detail?: ReactNode;
  onSelectPartner?: (handle: string) => void;
  onSelectOutsideFriend?: (row: FriendListRowModel) => void;
  onSelectBlocked?: (id: string) => void;
  onNavigate?: (href: string) => void;
  /** Reports whether a pointer or touch is currently on the partners list so its order holds still. */
  onPartnersPointerHoldChange?: (held: boolean) => void;
  /** Split-scroll coordination props supplied by the routed page container. */
  isDesktop?: boolean;
  historyKey?: string;
  detailKey?: string | null;
}

export function ContactsPageView({
  topStrip,
  headerState,
  headerActions,
  labels = null,
  partners: everyPartner,
  ownPartners: everyOwn = [],
  ownQuestions: askedOwn = null,
  onSelectOwn,
  isOwner = true,
  outsideFriends: everyFriend = [],
  proposals: proposed = null,
  blocked: everyBlocked = [],
  inviteHint: hint = null,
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
  isDesktop,
  historyKey,
  detailKey = null,
}: ContactsPageViewProps) {
  const { t } = useTranslation();
  // Narrowed by one label, the people are those who carry it, in their kinds as before. What is
  // not somebody with a label (a question, a proposal, the blocked) is not part of that list. On a row the
  // label he narrowed by is not said again.
  const by = labels?.selected ?? null;
  const carries = (key: string) => !by || (labels?.of[key] ?? []).includes(by);
  const labelsOf = (key: string) => (labels?.of[key] ?? []).filter((each) => each !== by);
  const partners = everyPartner.filter((each) => carries(each.handle));
  const ownPartners = everyOwn.filter((each) => carries(each.key));
  const outsideFriends = everyFriend.filter((each) => carries(`friend:${each.id}`));
  const ownQuestions = by ? null : askedOwn;
  const proposals = by ? null : proposed;
  const blocked = by ? [] : everyBlocked;
  const inviteHint = by ? null : hint;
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

  const hasOutside = outsideFriends.length > 0 || Boolean(proposals);
  const hasOwn = ownPartners.length > 0 || Boolean(ownQuestions);
  // This Avibe's own list is never empty once it was read (the main partner is always there). So with no
  // partner in hand the section still answers for itself: it is being read, or could not be read. It is not
  // "nobody", and what stands below must not look like the whole page.
  const partnersUnread = partners.length === 0 && (partnersLoading || Boolean(listError));
  const drawHere = partners.length > 0 || partnersUnread || !(hasOutside || hasOwn);
  // A heading where more than one kind is drawn.
  const twoKinds = [partners.length > 0 || partnersUnread, hasOwn, hasOutside].filter(Boolean).length > 1;
  /** What could not be read of the contacts, or how one gets a first one: under the last list that is drawn. */
  const friendsNote = friendsLoadError ? (
    <p role="status" className="px-1 pt-1 text-xs leading-relaxed text-muted">
      {friendsLoadError}
    </p>
  ) : inviteHint ? (
    <p className="px-1 pt-1 text-xs leading-relaxed text-muted">{inviteHint}</p>
  ) : null;

  const header = (
    <div
      data-contacts-title=""
      tabIndex={-1}
      className="rounded outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <WorkbenchPageHeader
        icon={<BookUser className="size-5" />}
        title={t('contacts.title')}
        subtitle={headerState}
        accent="mint"
        actions={headerActions}
      />
    </div>
  );

  const list = (
    <>
          {/* The door to the letters stands before the people, where one sees it on opening the page. */}
          {mailRow ? (
            <ContactsGroup>
              <ContactsValueRow
                dataDoor="mail"
                icon={Mail}
                label={t('contacts.mail.title')}
                selected={mailRow.selected}
                onClick={mailRow.onOpen}
              />
            </ContactsGroup>
          ) : null}

          {labels ? <LabelStrip labels={labels.all} selected={labels.selected} onSelect={labels.onSelect} /> : null}

          {/* The people, in kinds: this Avibe's partners, those on his others, then his contacts. A kind with nobody in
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
                        labels={labelsOf(partner.handle)}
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
                {twoKinds ? <PageSectionTitle title={t(isOwner ? 'contacts.own.section' : 'contacts.own.sectionManager')} /> : null}
                <ContactsGroup>
                  {ownQuestions}
                  {ownPartners.map((row) => (
                    <ContactsRow
                      key={row.key}
                      dataHandle={row.key}
                      lead={<ContactAvatar name={row.title} address={row.address ?? row.title} avatar={row.avatar} size={40} inList />}
                      title={row.title}
                      labels={labelsOf(row.key)}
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
                  {proposals}
                  {outsideFriends.map((row) => {
                    const key = `friend:${row.id}`;
                    return (
                      <ContactsRow
                        key={key}
                        dataHandle={key}
                        lead={<ContactAvatar name={row.title} address={row.address ?? row.title} avatar={row.avatar} size={40} inList />}
                        title={row.title}
                        labels={labelsOf(key)}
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
    </>
  );

  return (
    <WorkbenchSplitShell
      splitAt="md"
      columns="equal"
      maxWidth="5xl"
      headerGap="1.25rem"
      isSplit={isDesktop}
      topStrip={topStrip}
      header={header}
      list={list}
      detail={detail}
      detailOpen={detailOpen}
      historyKey={historyKey}
      detailKey={detailKey ?? selectedHandle ?? selectedOutsideKey ?? null}
    />
  );
}
