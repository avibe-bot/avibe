import type { WorkbenchProject } from '@/context/ApiContext';

import { readLocalSnapshot, writeLocalSnapshot } from '../localSnapshots';
import { WORKBENCH_LIST_PAGE_SIZE } from '../workbenchListPageSize';
import { ROOT } from './state';
import type { TopicPlace, TopicRowData } from './types';

// The one list as it last stood on this device, so opening the app draws it at
// once and at its final height, before the server answers
// (docs/plans/web-ui-local-cache.md; the store's rules hold: per reader,
// best-effort, gone with a sign-out or an authorization change).
//
// One record for the whole list, so a chat that moved can never be painted in two
// places. Its key is its own: a client from before the list, or this one with the
// switch off, neither finds it nor can mistake its rows for the old ones, and the
// old records (`projects:bootstrap`, `projects:sessions:*`) are not read as rows
// of this list, which have a sentence and a time of their own.
//
// No unread numbers are stored: the Inbox stores its map, and that is the number
// the reader sees beside this list.

const KEY = 'topics:list';
const SCHEMA = 1;
/** Rows kept per place at most: the first page. */
export const STORED_ROWS = WORKBENCH_LIST_PAGE_SIZE;
/** Places kept, the root and the open Projects before others. */
export const STORED_PLACES = 24;

/** ``more``: the server had further rows. The key to them is not stored, because a
 *  painted place is read from its beginning before it is paged. */
export type StoredTopicPage = { rows: TopicRowData[]; more: boolean; total: number };

export type StoredTopicList = {
  projects: WorkbenchProject[];
  pages: Record<string, StoredTopicPage>;
  unreadPlaces: Record<string, TopicPlace>;
};

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

const isTime = (value: unknown): boolean => typeof value === 'string' && !Number.isNaN(Date.parse(value));

const isSentence = (value: unknown): boolean =>
  value === null
  || (isRecord(value)
    && typeof value.text === 'string'
    && (value.kind === undefined || typeof value.kind === 'string')
    && (value.speaker === undefined || (isRecord(value.speaker)
      && (value.speaker.kind === 'you' || (value.speaker.kind === 'person' && typeof value.speaker.name === 'string'))))
    && typeof value.message_id === 'string'
    && isTime(value.at));

const isRow = (value: unknown): boolean =>
  isRecord(value)
  && typeof value.id === 'string'
  && (value.title === null || typeof value.title === 'string')
  && (value.project_id === null || typeof value.project_id === 'string')
  && typeof value.pinned === 'boolean'
  && typeof value.agent_status === 'string'
  && isTime(value.sorted_at)
  && isSentence(value.sentence)
  && isRecord(value.capabilities)
  && typeof value.capabilities.can_chat === 'boolean'
  && typeof value.capabilities.can_move === 'boolean'
  && typeof value.capabilities.can_edit === 'boolean';

const isPage = (value: unknown): boolean =>
  isRecord(value) && typeof value.more === 'boolean' && typeof value.total === 'number'
  && Array.isArray(value.rows) && value.rows.every(isRow);

const isProject = (value: unknown): boolean =>
  isRecord(value)
  && typeof value.id === 'string'
  && typeof value.scope_id === 'string'
  && typeof value.display_name === 'string'
  && typeof value.folder_path === 'string'
  && typeof value.created_at === 'string'
  && isRecord(value.capabilities)
  && typeof value.capabilities.can_chat === 'boolean';

// Whole or not at all: half a list would be drawn and then jump.
const parse = (value: unknown): StoredTopicList | null =>
  isRecord(value)
  && Array.isArray(value.projects) && value.projects.every(isProject)
  && isRecord(value.pages) && Object.values(value.pages).every(isPage) && ROOT in value.pages
  && isRecord(value.unreadPlaces)
  && Object.values(value.unreadPlaces).every((place) => place === null || typeof place === 'string')
    ? (value as unknown as StoredTopicList)
    : null;

export const readStoredTopicList = (): Promise<StoredTopicList | null> => readLocalSnapshot(KEY, SCHEMA, parse);

export const writeStoredTopicList = (list: StoredTopicList): Promise<void> => writeLocalSnapshot(KEY, SCHEMA, list);
