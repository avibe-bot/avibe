// Topics: ONE list (proposal; the owner's model, confirmed 2026-12-23). The section 话题 takes the place
// of 项目 on the phone's Workbench tab and in the desktop sidebar. In it stand, first, the topics that are
// in no Project, by latest movement; then the Projects in their fixed order, each a group of topics. A
// topic is a chat: with a partner, or an existing chat with its own Agent. One row for both.
//   TopicsHome      the section on the phone: the shipped section title with ONE plus, the root's card (a
//                   few rows, then one row that opens all), then a card per Project
//   TopicGroup      a Project's card. Closed, it carries what is unread in it and nothing stands below;
//                   open, it carries no number, shows its newest topics and one row that opens all
//   TopicRow        the face of who answers (it carries the mark of a running or failed Turn), the title
//                   with the count or the time, under it the first sentence of the newest answer. No
//                   standing menu
//   TopicsPage      all topics of one place (the root, or a Project), a page of its own
//   TopicLine       in a partner's main chat: the one quiet line into a topic
//   TopicsPlus      the one plus and what it offers: a topic, a Project
//   TopicSheet      a topic's menu on a phone (a long press): move, rename, pin, archive
//   MoveSheet       where it can go: no Project, or one of them
//   MoveAsk         asked only when others can read the Project it moves into
//   NewTopicWho     above the input of a new, still empty topic: who answers and, for a fresh Agent,
//                   in which Project it works
//   SidebarTopics   the same one list in the desktop sidebar, under the shipped section heading; `menu`
//                   and `drag` draw a row's menu and the moment of dragging
//   UnreadCount     the one sign for unread, also on the folded section's heading
// UNREAD (the owner's rule): counted ONCE, at the nearest place he can see. A topic's row carries its
// own. What is unread in topics behind a row for all stands on that row. A closed Project carries its
// total and an open one none. The folded section carries the total on its heading. Every number counts
// unread answers, so the numbers of the rows add up to the Project's and to the Inbox's.
// Sizes are the product's tokens of the same size as the shipped rows this list stands among.
// Every way from one state to the next is a link, so a state can be an address.
import type { ReactNode } from 'react';
import {
  Archive,
  Check,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  CornerDownRight,
  Ellipsis,
  Folder,
  FolderInput,
  FolderOpen,
  FolderPlus,
  MessageSquarePlus,
  Pencil,
  Pin,
  Plus,
} from 'lucide-react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';

import { ConfirmDialog } from '@/components/ui/confirm-dialog';
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import { Popover, PopoverAnchor, PopoverContent } from '@/components/ui/popover';
import { BackendAvatar } from '@/components/visual/BackendIcon';
import { PageSectionTitle } from '@/components/workbench/PageSectionTitle';
import { BotFace } from '@/components/workbench/bots/BotFace';
import type { BotAvatar } from '@/lib/bots';
import { formatRelativeTime } from '@/lib/relativeTime';

type Backend = Parameters<typeof BackendAvatar>[0]['backend'];

export interface TopicView {
  /** The Session that answers it; the row and the line lead to its chat. */
  sessionId: string;
  title: string;
  /** Who answers: a partner, or the chat's own Agent. */
  partner?: { name: string; avatar: BotAvatar | null };
  agent?: { name: string; backend: string };
  /** The first sentence of the newest answer, as plain text; none yet: the title stands alone. */
  sentence: string;
  /** ISO time of its latest movement. */
  movedAt: string;
  /** Unread answers in it. */
  unread: number;
  /** A Turn runs in it, or its last one failed: the face carries the mark, so no dot stands in front. */
  state?: 'running' | 'failed';
}

export interface GroupView {
  id: string;
  name: string;
  total: number;
  /** What is unread in it. Its row carries this only while it is closed. */
  unread: number;
  /** Open: what is unread in topics that are not among `rows`; the row for all carries it. */
  unreadRest: number;
  open: boolean;
  /** Its newest topics, drawn while it is open. Closed, nothing stands below it. */
  rows: TopicView[];
  toggleTo: string;
  allTo: string;
  newTo: string;
}

/** The topics in no Project: the newest, how many there are, and what is unread behind the row for all. */
export interface RootView {
  rows: TopicView[];
  total: number;
  unread: number;
  unreadRest: number;
  allTo: string;
}

export interface PlaceView {
  /** null is the root: in no Project. */
  id: string | null;
  name: string;
  current?: boolean;
  to: string;
}

const noop = () => {};
const chatOf = (topic: TopicView) => `/chat/${encodeURIComponent(topic.sessionId)}`;

/** Unread, wherever it stands: on a topic, a closed Project, a row for all, the folded section. */
export function UnreadCount({ value }: { value: number }) {
  return (
    <span data-unread-count="" className="shrink-0 rounded-full bg-mint px-1.5 py-0.5 font-mono text-scope-badge font-bold leading-none tracking-normal text-primary-foreground">
      {value > 99 ? '99+' : value}
    </span>
  );
}

/** The state of a topic, at the lower right of its face, as the partners' strip marks a running Turn:
 *  mint and pulsing while one runs, red and still when the last one failed. Idle shows nothing.
 *  Failed means what the red dot on today's Session row means, and goes when that one goes. It is no
 *  count and no unread, so a closed Project does not carry it. */
function StateMark({ state, small }: { state: 'running' | 'failed'; small?: boolean }) {
  const dot = small ? 'size-1.5' : 'size-2';
  return (
    <span className={clsx('absolute -bottom-0.5 -right-0.5 grid place-items-center rounded-full bg-surface', small ? 'size-2.5' : 'size-3.5')}>
      <span className={clsx('relative', dot)}>
        {state === 'running' ? <span className="absolute inset-0 animate-ping rounded-full bg-mint opacity-70 motion-reduce:animate-none" /> : null}
        <span className={clsx('relative block rounded-full', dot, state === 'running' ? 'bg-mint shadow-glow-dot-mint' : 'bg-destructive')} />
      </span>
    </span>
  );
}

/** Who answers in a topic: a partner's face, or the Agent's own mark. */
function Face({ topic, small }: { topic: TopicView; small?: boolean }) {
  return (
    <span className="relative inline-grid shrink-0">
      {topic.partner ? (
        <BotFace avatar={topic.partner.avatar} name={topic.partner.name} size={small ? 18 : 24} inList />
      ) : (
        // An Agent's own mark, quiet in a plain circle: a partner's face is the one with colour.
        <span className={clsx('grid place-items-center rounded-full bg-wash text-muted', small ? 'size-4.5' : 'size-6')}>
          <BackendAvatar backend={(topic.agent?.backend ?? 'vibey') as Backend} size={small ? 11 : 15} />
        </span>
      )}
      {topic.state ? <StateMark state={topic.state} small={small} /> : null}
    </span>
  );
}

/** A row on a phone. Its menu opens with a long press; nothing stands on the row for it. */
export function TopicRow({ topic }: { topic: TopicView }) {
  const { t } = useTranslation();
  return (
    <Link
      to={chatOf(topic)}
      data-topic={topic.sessionId}
      draggable={false}
      className="press press-surface flex min-w-0 select-none items-center gap-2.5 rounded-lg px-3 py-2 text-left hover:bg-wash active:bg-wash-press"
    >
      <Face topic={topic} />
      <span className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="flex items-center gap-2">
          <span className="min-w-0 flex-1 truncate text-scope-row font-medium text-foreground">{topic.title}</span>
          {topic.unread > 0 ? <UnreadCount value={topic.unread} /> : <span className="shrink-0 text-scope-meta text-muted">{formatRelativeTime(topic.movedAt, t)}</span>}
        </span>
        {topic.sentence ? <span className="truncate text-scope-body text-muted">{topic.sentence}</span> : null}
      </span>
    </Link>
  );
}

const card = 'overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0';
/** A count at the right end of a centred line, in the column where the rows carry theirs. */
const atRowEnd = 'absolute inset-y-0 right-3 flex items-center';

/** The row that opens all topics of a place. What is unread behind it stands in the rows' own column. */
const AllRow = ({ to, label, unread }: { to: string; label: string; unread: number }) => (
  <Link to={to} data-topics-all="" className="relative flex items-center justify-center gap-1 rounded-lg px-3 py-2.5 text-scope-body font-medium text-cyan-ink hover:bg-cyan/5">
    {label}
    <ChevronRight className="size-3.5" />
    {unread > 0 ? (
      <span className={atRowEnd}>
        <UnreadCount value={unread} />
      </span>
    ) : null}
  </Link>
);

/** A Project on a phone: a group of topics. */
export function TopicGroup({ group, allLabel }: { group: GroupView; allLabel: (n: number) => string }) {
  const Icon = group.open ? FolderOpen : Folder;
  return (
    <div data-topic-group={group.id} className={card}>
      <div className="flex items-center pr-1.5">
        <Link to={group.toggleTo} aria-expanded={group.open} className="flex min-w-0 flex-1 items-center gap-2.5 px-4 py-3.5 text-left">
          <Icon className={clsx('size-4 shrink-0', group.open ? 'text-cyan-ink' : 'text-muted')} />
          <span className="min-w-0 flex-1 truncate text-sm font-semibold">{group.name}</span>
          {!group.open && group.unread > 0 ? <UnreadCount value={group.unread} /> : null}
        </Link>
        <span className="grid size-8 shrink-0 place-items-center text-muted">
          <Ellipsis className="size-4" />
        </span>
        <Link to={group.newTo} className="grid size-8 shrink-0 place-items-center text-muted">
          <Plus className="size-4" />
        </Link>
      </div>
      {group.open && group.rows.length > 0 ? (
        <div className="flex flex-col gap-0.5 border-t border-border px-2 py-2">
          {group.rows.map((topic) => (
            <TopicRow key={topic.sessionId} topic={topic} />
          ))}
          {group.total > group.rows.length ? <AllRow to={group.allTo} label={allLabel(group.total)} unread={group.unreadRest} /> : null}
        </div>
      ) : null}
    </div>
  );
}

/** The one plus, and what it offers: a topic, a Project. */
export function TopicsPlus({ open, to, topicTo, projectTo, label, topicLabel, projectLabel, compact }: {
  /** The menu is up. */
  open?: boolean;
  /** Where a press on the plus leads: the same place with its menu up. */
  to: string;
  topicTo: string;
  projectTo: string;
  /** The plus's spoken name. */
  label: string;
  topicLabel: string;
  projectLabel: string;
  /** In the sidebar's heading the plus is a size smaller, as its neighbours there. */
  compact?: boolean;
}) {
  const item = 'flex w-full items-center gap-2 rounded px-2 py-2 text-left text-scope-row text-foreground hover:bg-wash';
  return (
    <Popover open={open ?? false}>
      <PopoverAnchor asChild>
        <Link to={to} data-topics-plus="" aria-label={label} className={clsx('grid shrink-0 place-items-center rounded-md text-muted hover:bg-wash hover:text-foreground', compact ? 'size-7' : 'size-8')}>
          <Plus className={compact ? 'size-4' : 'size-4.5'} />
        </Link>
      </PopoverAnchor>
      <PopoverContent align="end" className="w-44 p-1" onOpenAutoFocus={(event) => event.preventDefault()}>
        <Link to={topicTo} replace data-new-topic="" className={item}>
          <MessageSquarePlus className="size-4 text-muted" />
          {topicLabel}
        </Link>
        <Link to={projectTo} replace className={item}>
          <FolderPlus className="size-4 text-muted" />
          {projectLabel}
        </Link>
      </PopoverContent>
    </Popover>
  );
}

/** The section on the phone's Workbench tab. */
export function TopicsHome({ title, plus, root, groups, allLabel }: {
  title: string;
  /** The one plus, with its menu. */
  plus: ReactNode;
  /** Topics in no Project. Nothing is drawn for none: the section then starts with the Projects. */
  root: RootView;
  groups: GroupView[];
  allLabel: (n: number) => string;
}) {
  return (
    <>
      <PageSectionTitle title={title} action={plus} />
      {root.total > 0 ? (
        <div data-topic-root="" className={card}>
          <div className="flex flex-col gap-0.5 px-2 py-2">
            {root.rows.map((topic) => (
              <TopicRow key={topic.sessionId} topic={topic} />
            ))}
            {root.total > root.rows.length ? <AllRow to={root.allTo} label={allLabel(root.total)} unread={root.unreadRest} /> : null}
          </div>
        </div>
      ) : null}
      {groups.map((group) => (
        <TopicGroup key={group.id} group={group} allLabel={allLabel} />
      ))}
    </>
  );
}

/** All topics of one place: a page of its own, so the Workbench tab keeps its height. */
export function TopicsPage({ title, backTo, topics, more, moreUnread = 0 }: {
  title: string;
  backTo: string;
  topics: TopicView[];
  /** The line that loads older topics, while there are some. */
  more?: string;
  /** What is unread in topics it has not loaded yet: that line carries it. */
  moreUnread?: number;
}) {
  return (
    <div data-topics-page="" className="mx-auto flex max-w-xl flex-col gap-2">
      <div className="flex h-8 items-center gap-1">
        <Link to={backTo} aria-label={title} className="-ml-1 grid size-8 place-items-center rounded-lg text-muted hover:bg-wash">
          <ChevronLeft className="size-4.5" />
        </Link>
        <h2 className="min-w-0 truncate text-scope-row font-semibold text-muted">{title}</h2>
      </div>
      <div className={card}>
        <div className="flex flex-col gap-0.5 px-2 py-2">
          {topics.map((topic) => (
            <TopicRow key={topic.sessionId} topic={topic} />
          ))}
          {more ? (
            <div className="relative px-3 py-2.5 text-center text-scope-body text-muted">
              {more}
              {moreUnread > 0 ? (
                <span className={atRowEnd}>
                  <UnreadCount value={moreUnread} />
                </span>
              ) : null}
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );
}

/** The quiet line in the partner's main chat: one mark (↳, or the partner's face where it opened the topic
 *  itself), the title, the way in. No #: in a chat that already means a mentioned Session. */
export function TopicLine({ topic, opener }: { topic: TopicView; opener?: ReactNode }) {
  return (
    <Link
      to={chatOf(topic)}
      data-topic-line={topic.sessionId}
      className="flex min-h-9 w-full items-center gap-1.5 rounded-lg px-1 text-scope-sentence text-muted hover:bg-wash active:bg-wash-press"
    >
      {opener ?? <CornerDownRight className="size-3.5 shrink-0" />}
      <span className="min-w-0 truncate font-medium text-secondary-foreground">{topic.title}</span>
      <ChevronRight className="size-3.5 shrink-0" />
    </Link>
  );
}

// ----- A topic's menu, and moving it -----

export interface TopicMenuWords {
  move: string;
  rename: string;
  pin: string;
  archive: string;
}

const sheetRow = 'flex w-full items-center gap-3 rounded-lg px-3 py-3 text-left text-sm hover:bg-wash active:bg-wash-press';
const ink = 'text-foreground';

/** A topic's menu on a phone: a sheet from below, opened by a long press on its row. Everything else of
 *  today's menu of a chat stays under the menu inside the topic. */
export function TopicSheet({ topic, words, moveTo }: { topic: TopicView; words: TopicMenuWords; moveTo: string }) {
  return (
    <Dialog open onOpenChange={noop}>
      <DialogContent className="gap-1 max-md:px-3 max-md:pt-3" aria-describedby={undefined}>
        <DialogTitle className="flex items-center gap-2.5 px-3 pb-1.5 text-sm font-semibold">
          <Face topic={topic} />
          <span className="min-w-0 truncate">{topic.title}</span>
        </DialogTitle>
        <Link to={moveTo} replace data-topic-move="" className={clsx(sheetRow, ink)}>
          <FolderInput className="size-4.5 text-muted" />
          {words.move}
        </Link>
        <span className={clsx(sheetRow, ink)}>
          <Pencil className="size-4.5 text-muted" />
          {words.rename}
        </span>
        <span className={clsx(sheetRow, ink)}>
          <Pin className="size-4.5 text-muted" />
          {words.pin}
        </span>
        <span className={clsx(sheetRow, ink)}>
          <Archive className="size-4.5 text-muted" />
          {words.archive}
        </span>
      </DialogContent>
    </Dialog>
  );
}

const PlaceRows = ({ places, className, small }: { places: PlaceView[]; className: string; small?: boolean }) => (
  <>
    {places.map((place) => {
      const icon = small ? 'size-3.5 text-muted' : 'size-4.5 text-muted';
      const inner = (
        <>
          {place.id === null ? <CornerDownRight className={clsx(icon, '-scale-x-100')} /> : <Folder className={icon} />}
          <span className="min-w-0 flex-1 truncate">{place.name}</span>
          {place.current ? <Check className="size-4 text-mint-ink" /> : null}
        </>
      );
      return place.current ? (
        <span key={place.id ?? 'root'} className={clsx(className, 'text-muted')}>
          {inner}
        </span>
      ) : (
        <Link key={place.id ?? 'root'} to={place.to} replace data-place={place.id ?? 'root'} className={clsx(className, ink)}>
          {inner}
        </Link>
      );
    })}
  </>
);

/** Where a topic can go: no Project first, then the Projects in their order. The same for thumb and mouse. */
export function MoveSheet({ title, places }: { title: string; places: PlaceView[] }) {
  return (
    <Dialog open onOpenChange={noop}>
      <DialogContent className="gap-1 max-md:px-3 max-md:pt-3" aria-describedby={undefined}>
        <DialogTitle className="px-3 pb-1.5 text-sm font-semibold">{title}</DialogTitle>
        <PlaceRows places={places} className={sheetRow} />
      </DialogContent>
    </Dialog>
  );
}

/** Asked before a topic moves into a Project that others can read; moving out asks nothing, and nothing
 *  confirms a move afterwards but the list itself. */
export function MoveAsk({ title, description, confirm, cancel }: { title: string; description: string; confirm: string; cancel: string }) {
  return <ConfirmDialog open onOpenChange={noop} onConfirm={noop} title={title} description={description} confirmLabel={confirm} cancelLabel={cancel} />;
}

/** Above the input of a new, still empty topic: who answers, and for a fresh Agent the Project it works in.
 *  The topic comes into being with its first message, so until then nothing stands in the header to rename,
 *  move, archive or visualize. */
export function NewTopicWho({ who, project }: { who: TopicView; project?: string }) {
  const chip = 'inline-flex h-8 min-w-0 items-center gap-1.5 rounded-full border border-edge bg-surface pl-1 pr-2 text-scope-sentence font-medium text-foreground shadow-elevation-0';
  return (
    <div data-new-topic-who="" className="flex items-center gap-2">
      <span className={chip}>
        <Face topic={who} />
        <span className="truncate">{who.partner?.name ?? who.agent?.name}</span>
        <ChevronDown className="size-3.5 shrink-0 text-muted" />
      </span>
      {project ? (
        <span className={clsx(chip, 'pl-2.5')}>
          <Folder className="size-3.5 shrink-0 text-muted" />
          <span className="truncate">{project}</span>
          <ChevronDown className="size-3.5 shrink-0 text-muted" />
        </span>
      ) : null}
    </div>
  );
}

// ----- The desktop sidebar -----

/** A row of the desktop sidebar: one line, and no time, as its rows have none. */
function SidebarTopicRow({ topic, inGroup, selected, menu }: { topic: TopicView; inGroup?: boolean; selected?: boolean; menu?: ReactNode }) {
  return (
    <div className="group/sess relative">
      <Link
        to={chatOf(topic)}
        data-topic={topic.sessionId}
        className={clsx(
          'flex items-center gap-2 rounded-md py-1.5 pr-2.5 text-left transition-colors',
          inGroup ? 'pl-6.5' : 'pl-2.5',
          selected ? 'session-row-selected font-semibold text-foreground' : 'hover:bg-wash',
        )}
      >
        <Face topic={topic} small />
        <span className="min-w-0 flex-1 truncate text-scope-body font-medium text-foreground">{topic.title}</span>
        {menu ? <span className="size-5 shrink-0" /> : topic.unread > 0 ? <UnreadCount value={topic.unread} /> : null}
      </Link>
      {menu}
    </div>
  );
}

const sidebarAll = 'flex items-center gap-1 rounded-md py-1.5 pr-2.5 text-scope-meta font-medium text-muted transition-colors hover:bg-wash hover:text-foreground';
const menuRow = 'flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-scope-sentence hover:bg-wash';
/** What is unread behind a row for all: at the right edge, in the column of the rows' own counts. */
const AllCount = ({ value }: { value: number }) => (
  <span className="ml-auto flex items-center">
    <UnreadCount value={value} />
  </span>
);

export interface SidebarMenu {
  /** The row whose menu is open (the ⋯ under the pointer, or a right click). */
  sessionId: string;
  words: TopicMenuWords;
  /** Set once 「移到…」 was chosen: the same menu then lists the places. */
  places?: PlaceView[];
}

export interface SidebarDrag {
  /** The row in his hand. */
  sessionId: string;
  /** The Project under the pointer. */
  over: string;
  /** The place for "out of every Project", shown while he drags. */
  rootLabel: string;
}

function RowMenu({ menu }: { menu: SidebarMenu }) {
  return (
    <Popover open>
      <PopoverAnchor asChild>
        <span className="absolute right-1.5 top-1/2 flex size-5 -translate-y-1/2 items-center justify-center rounded-md bg-wash text-foreground">
          <Ellipsis className="size-3" />
        </span>
      </PopoverAnchor>
      <PopoverContent align="start" side="right" sideOffset={8} className="w-44 p-1" onOpenAutoFocus={(event) => event.preventDefault()}>
        {menu.places ? (
          <>
            <div className="flex items-center gap-1 px-1 pb-1 pt-0.5 text-scope-meta font-semibold text-muted">
              <ChevronLeft className="size-3.5" />
              {menu.words.move}
            </div>
            <PlaceRows places={menu.places} className={menuRow} small />
          </>
        ) : (
          <>
            <span className={clsx(menuRow, ink, 'bg-wash')}>
              <FolderInput className="size-3.5 text-muted" />
              <span className="flex-1">{menu.words.move}</span>
              <ChevronRight className="size-3.5 text-muted" />
            </span>
            <span className={clsx(menuRow, ink)}>
              <Pencil className="size-3.5 text-muted" />
              {menu.words.rename}
            </span>
            <span className={clsx(menuRow, ink)}>
              <Pin className="size-3.5 text-muted" />
              {menu.words.pin}
            </span>
            <span className={clsx(menuRow, ink)}>
              <Archive className="size-3.5 text-muted" />
              {menu.words.archive}
            </span>
          </>
        )}
      </PopoverContent>
    </Popover>
  );
}

/** The one list in the desktop sidebar, under the shipped section heading (which keeps search, then the
 *  one plus, then the chevron that folds the section; folded, the heading carries an UnreadCount). */
export function SidebarTopics({ root, groups, allLabel, selected, menu, drag }: {
  root: RootView;
  groups: GroupView[];
  allLabel: (n: number) => string;
  /** The topic that is open in the main area. */
  selected?: string;
  menu?: SidebarMenu;
  /** A later step: dragging a topic into a Project, or out of every one. */
  drag?: SidebarDrag;
}) {
  const row = (topic: TopicView, inGroup: boolean) =>
    drag?.sessionId === topic.sessionId ? (
      // Its place while it is in his hand: kept, and empty.
      <div key={topic.sessionId} className={clsx('h-8 rounded-md border border-dashed border-muted/40', inGroup ? 'ml-6.5' : '')} />
    ) : (
      <SidebarTopicRow
        key={topic.sessionId}
        topic={topic}
        inGroup={inGroup}
        selected={selected === topic.sessionId}
        menu={menu?.sessionId === topic.sessionId ? <RowMenu menu={menu} /> : undefined}
      />
    );
  const dragged = drag ? [...root.rows, ...groups.flatMap((group) => group.rows)].find((topic) => topic.sessionId === drag.sessionId) : undefined;
  return (
    <div className="relative flex flex-col gap-0.5">
      {root.total > 0 ? (
        <div className={clsx('flex flex-col gap-0.5 rounded-md', drag ? 'outline-dashed outline-1 outline-muted/40' : '')}>
          {root.rows.map((topic) => row(topic, false))}
          {root.total > root.rows.length ? (
            <Link to={root.allTo} data-topics-all="" className={clsx(sidebarAll, 'pl-9')}>
              {allLabel(root.total)}
              <ChevronRight className="size-3" />
              {root.unreadRest > 0 ? <AllCount value={root.unreadRest} /> : null}
            </Link>
          ) : null}
        </div>
      ) : drag ? (
        // Nothing stands at the root yet: while he drags, its place shows, so a topic can leave its Project.
        <div data-drop-root="" className="flex h-8 items-center gap-2 rounded-md border border-dashed border-muted/40 pl-2.5 text-scope-body text-muted">
          <CornerDownRight className="size-3.5 -scale-x-100" />
          {drag.rootLabel}
        </div>
      ) : null}
      {groups.map((group) => {
        const Icon = group.open ? FolderOpen : Folder;
        const lit = drag?.over === group.id;
        return (
          <div key={group.id} data-topic-group={group.id} className="relative flex flex-col gap-0.5">
            <div className={clsx('group flex items-center gap-1.5 rounded-md py-1.5 pl-3 pr-2 transition', lit ? 'bg-mint/10' : 'hover:bg-wash')}>
              <Link to={group.toggleTo} aria-expanded={group.open} className="flex min-w-0 flex-1 items-center gap-1.5 text-left">
                <Icon className={clsx('size-3.5 shrink-0', group.open || lit ? 'text-cyan-ink' : 'text-muted')} />
                <span className="flex-1 truncate text-scope-body font-medium text-foreground">{group.name}</span>
              </Link>
              {!group.open && group.unread > 0 ? <UnreadCount value={group.unread} /> : null}
            </div>
            {lit && dragged ? (
              // In his hand: opaque and on top, no heavier than a card.
              <div data-dragged="" className="pointer-events-none absolute left-12 top-6 z-10 flex w-44 items-center gap-2 rounded-md border border-edge bg-surface py-1.5 pl-2.5 pr-2.5 shadow-elevation-1">
                <Face topic={dragged} small />
                <span className="min-w-0 flex-1 truncate text-scope-body font-medium text-foreground">{dragged.title}</span>
              </div>
            ) : null}
            {group.open ? group.rows.map((topic) => row(topic, true)) : null}
            {group.open && group.total > group.rows.length ? (
              <Link to={group.allTo} data-topics-all="" className={clsx(sidebarAll, 'pl-13')}>
                {allLabel(group.total)}
                <ChevronRight className="size-3" />
                {group.unreadRest > 0 ? <AllCount value={group.unreadRest} /> : null}
              </Link>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}
