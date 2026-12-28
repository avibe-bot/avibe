import type { WorkbenchProject } from '@/context/ApiContext';

import type { TopicPlace, TopicRowData, TopicSearchRow } from './types';

// What `/api/topic-list` answers. The numbers of unread messages in here are for
// the frames before the page's own unread map is there (see `unread.ts`).

export type TopicWireRow = TopicRowData & { unread: number };

/** The rows of one place as far as they were asked for. `next` is opaque and holds
 *  the KEY of the last row, so rows that move meanwhile do not shift the next page. */
export type TopicRowsAnswer = { rows: TopicWireRow[]; next: string | null; unread_rest: number };

export type TopicPageAnswer = TopicRowsAnswer & { total: number; unread: number };

export type PartnerTopicsPageAnswer = { rows: TopicWireRow[]; next: string | null; total?: number };

export type TopicSearchAnswer = { rows: TopicSearchRow[] };

export type TopicListAnswer = {
  root: TopicPageAnswer;
  projects: (WorkbenchProject & { total: number; unread: number })[];
  open: Record<string, TopicRowsAnswer | undefined>;
  /** The place of every unread chat of this list, and of no other chat. */
  unread_projects: Record<string, TopicPlace>;
};
