import type { WorkbenchProject, WorkbenchSession } from '@/context/ApiContext';
import type { RowSummary } from '../conversationRowSummary';

// The one list of topics: every open chat of the reader, in its Project or at
// the root. An existing Session is a topic; its Project is its only place.

/** The last message a person can see in a topic, short: the one ``sorted_at`` is the time of. */
export type TopicSentence = RowSummary & {
  message_id: string;
  /** Rises with every rewrite of the same message, so a late event never brings
   *  back words that were replaced. */
  revision?: number;
  at: string;
};

export type TopicRowData = WorkbenchSession & {
  /** The partner's handle once a partner has topics; null for a chat of today. */
  partner: string | null;
  /** null: no words yet. The title stands alone and the row keeps its height. */
  sentence: TopicSentence | null;
  /** The time a row is sorted by and shows. Never ``last_active_at``. */
  sorted_at: string;
  capabilities: { can_chat: boolean; can_move: boolean; can_edit: boolean };
};

/** A Project's id, or null for the root. */
export type TopicPlace = string | null;

export type TopicGroup = {
  /** null: not loaded yet. */
  rows: TopicRowData[] | null;
  /** Open topics in this place, whether or not they are among the rows. */
  total: number;
  hasMore: boolean;
  loading: boolean;
  loadingMore: boolean;
  error: boolean;
};

/** ``ask-shared``: others can read the target; nothing has moved, and the same
 *  move goes through with ``confirmShared`` once the reader has said yes. */
export type MoveResult = 'moved' | 'ask-shared' | 'failed';

export type TopicSearchRow = {
  id: string;
  title: string | null;
  pinned: boolean;
  sorted_at: string;
  partner: string | null;
  agent_backend: string | null;
};

export type TopicSearchParams = {
  q?: string;
  limit?: number;
  exclude?: string | null;
};

export interface TopicList {
  projects: WorkbenchProject[] | null;
  /** The list is the server's answer, not the one stored on this device. */
  projectsLoaded: boolean;
  projectsError: string | null;
  group(place: TopicPlace): TopicGroup;
  isOpen(projectId: string): boolean;
  toggle(projectId: string): void;
  loadMore(place: TopicPlace): void;
  reload(place: TopicPlace): void;
  move(sessionId: string, to: TopicPlace, options?: { confirmShared?: boolean }): Promise<MoveResult>;
  search?(params?: TopicSearchParams): Promise<TopicSearchRow[]>;
}

/** Unread messages, each counted at one place (see ``unread.ts``). */
export interface TopicUnread {
  /** Of one topic. */
  of(sessionId: string): number;
  /** Of every topic in a place: the number on a closed Project's row. */
  total(place: TopicPlace): number;
  /** Of the topics in a place that are not among the rows shown. */
  beyond(place: TopicPlace, shownIds: readonly string[]): number;
  /** Of the whole list: the number on the folded section's heading. */
  all(): number;
}
