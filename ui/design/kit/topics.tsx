// Unshipped proposals for Topics that the product does not render yet.
// Every shipped surface of the one list (TopicsHome, TopicGroup, TopicRow, TopicsPlacePage,
// TopicRowMenu, MovePlacesList, MoveSharedConfirmDialog, SidebarTopics, NewTopicPicker) is drawn
// directly by the product components in `ui/design/frames/topics/one-list.design.tsx` and
// `ui/design/frames/topics/plus.design.tsx`.
//
// Remaining proposals (delete each as soon as its product surface ships):
//   - `TopicLineProposal`   — quiet line into a spawned topic under a partner's reply in its main chat
//   - `SidebarDragProposal` — dragging a topic row with the mouse between Projects or out to root
import type { ReactNode } from 'react';
import { ChevronRight, CornerDownRight, Folder, FolderOpen } from 'lucide-react';
import clsx from 'clsx';
import { Link } from 'react-router-dom';

import { TopicCount } from '@/components/workbench/topics/TopicCount';
import { TopicFace } from '@/components/workbench/topics/TopicFace';
import type { WorkbenchProject } from '@/context/ApiContext';
import type { TopicRowData } from '@/lib/topicList/types';

/** Proposal (unshipped): the quiet line in a partner's main chat below its first reply, leading into
 *  the spawned topic. One mark (↳, or the partner's face when the partner opened it), title, chevron. */
export function TopicLineProposal({ topic, opener }: { topic: TopicRowData; opener?: ReactNode }) {
  return (
    <Link
      to={`/chat/${encodeURIComponent(topic.id)}`}
      data-topic-line={topic.id}
      className="flex min-h-9 w-full items-center gap-1.5 rounded-lg px-1 text-scope-sentence text-muted hover:bg-wash active:bg-wash-press"
    >
      {opener ?? <CornerDownRight className="size-3.5 shrink-0" />}
      <span className="min-w-0 truncate font-medium text-secondary-foreground">{topic.title}</span>
      <ChevronRight className="size-3.5 shrink-0" />
    </Link>
  );
}

export interface SidebarDragProposalProps {
  rootRows: readonly TopicRowData[];
  projects: readonly WorkbenchProject[];
  rowsByProject: Readonly<Record<string, readonly TopicRowData[]>>;
  openProjects: ReadonlySet<string>;
  unreadBySession: Readonly<Record<string, number>>;
  selectedSessionId?: string;
  /** The topic row currently in the user's hand. */
  draggedSessionId: string;
  /** The Project currently highlighted under the pointer. */
  overProjectId: string;
  /** Drop target label for moving out of every Project while dragging. */
  rootLabel: string;
}

/** Proposal (unshipped): dragging a topic row with the mouse into another Project or out to root.
 *  Reuses shipped `TopicFace` and `TopicCount` so every token and face matches `SidebarTopics`. */
export function SidebarDragProposal({
  rootRows,
  projects,
  rowsByProject,
  openProjects,
  unreadBySession,
  selectedSessionId,
  draggedSessionId,
  overProjectId,
  rootLabel,
}: SidebarDragProposalProps) {
  const allRows = [...rootRows, ...Object.values(rowsByProject).flat()];
  const dragged = allRows.find((row) => row.id === draggedSessionId);

  const renderRow = (topic: TopicRowData, inGroup: boolean) => {
    if (topic.id === draggedSessionId) {
      return (
        <div
          key={topic.id}
          className={clsx('h-8 rounded-md border border-dashed border-muted/40', inGroup ? 'ml-6.5' : '')}
        />
      );
    }
    const unread = unreadBySession[topic.id] ?? 0;
    const selected = selectedSessionId === topic.id;
    return (
      <div
        key={topic.id}
        data-topic={topic.id}
        className={clsx(
          'flex items-center gap-2 rounded-md py-1.5 pr-2 text-left',
          inGroup ? 'pl-6.5' : 'pl-2.5',
          selected ? 'session-row-selected font-semibold text-foreground' : 'hover:bg-wash',
        )}
      >
        <TopicFace topic={topic} size={18} dotWell="bg-[var(--sidebar-background)]" />
        <span className="min-w-0 flex-1 truncate text-scope-body font-medium text-foreground">
          {topic.title}
        </span>
        <TopicCount count={unread} />
      </div>
    );
  };

  return (
    <div className="relative flex flex-col gap-0.5">
      {rootRows.length > 0 ? (
        <div className="flex flex-col gap-0.5 rounded-md outline-dashed outline-1 outline-muted/40">
          {rootRows.map((topic) => renderRow(topic, false))}
        </div>
      ) : (
        <div
          data-drop-root=""
          className="flex h-8 items-center gap-2 rounded-md border border-dashed border-muted/40 pl-2.5 text-scope-body text-muted"
        >
          <CornerDownRight className="size-3.5 -scale-x-100" />
          {rootLabel}
        </div>
      )}
      {projects.map((project) => {
        const open = openProjects.has(project.id);
        const lit = overProjectId === project.id;
        const rows = rowsByProject[project.id] ?? [];
        const totalUnread = rows.reduce((sum, row) => sum + (unreadBySession[row.id] ?? 0), 0);
        const Icon = open ? FolderOpen : Folder;
        return (
          <div key={project.id} data-topic-group={project.id} className="relative flex flex-col gap-0.5">
            <div
              className={clsx(
                'group flex items-center gap-1.5 rounded-md py-1.5 pl-3 pr-2 transition',
                lit ? 'bg-mint/10' : 'hover:bg-wash',
              )}
            >
              <span className="flex min-w-0 flex-1 items-center gap-1.5 text-left">
                <Icon className={clsx('size-3.5 shrink-0', open || lit ? 'text-cyan-ink' : 'text-muted')} />
                <span className="flex-1 truncate text-scope-body font-medium text-foreground">
                  {project.display_name}
                </span>
              </span>
              {!open && <TopicCount count={totalUnread} />}
            </div>
            {lit && dragged ? (
              <div
                data-dragged=""
                className="pointer-events-none absolute left-12 top-6 z-10 flex w-44 items-center gap-2 rounded-md border border-edge bg-surface px-2.5 py-1.5 shadow-elevation-1"
              >
                <TopicFace topic={dragged} size={18} dotWell="bg-surface" />
                <span className="min-w-0 flex-1 truncate text-scope-body font-medium text-foreground">
                  {dragged.title}
                </span>
              </div>
            ) : null}
            {open ? rows.map((topic) => renderRow(topic, true)) : null}
          </div>
        );
      })}
    </div>
  );
}
