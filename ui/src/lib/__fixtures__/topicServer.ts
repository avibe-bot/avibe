import { vi } from 'vitest';

import { ApiError, type WorkbenchEventHandlers, type WorkbenchProject, type WorkbenchSession } from '@/context/ApiContext';

import type { TopicPlace, TopicSearchParams, TopicSentence } from '../topicList/types';
import type {
  PartnerTopicsPageAnswer,
  TopicListAnswer,
  TopicPageAnswer,
  TopicSearchAnswer,
  TopicWireRow,
} from '../topicList/wire';

// A server for the one list of topics, as the wire describes it: it holds chats,
// answers the reads and the move from what it holds at the moment it is asked, and
// says on the stream what changed. A held answer is still the one from when it was
// asked, which is how an answer gets older than an event.

export type Chat = {
  id: string;
  title: string;
  place: TopicPlace;
  pinned: boolean;
  at: string;
  sentence: TopicSentence | null;
  unread: number;
  agent_status: 'idle' | 'running' | 'failed';
  /** The Agent's own conversation, once its first turn has bound one. */
  native: string | null;
};

type Page = { rows: TopicWireRow[]; next: string | null; unread_rest: number };
type Request = { what: 'list' | 'page' | 'search' | 'row' | 'move'; detail: string; release: () => void; fail?: Error };

/** ``seconds`` after a fixed noon, as the server writes times: whole seconds. */
export const at = (seconds: number) => new Date(Date.UTC(2026, 0, 5, 12, 0, seconds)).toISOString().replace('.000Z', '+00:00');

export const projectOf = (id: string): WorkbenchProject => ({
  id,
  scope_id: `avibe::project::${id}`,
  display_name: `Project ${id}`,
  folder_path: `/tmp/${id}`,
  created_at: at(0),
  last_active_at: null,
  archived: false,
  default_agent: null,
  capabilities: { can_chat: true, has_folder: true },
});

export const sessionOf = (chat: Chat): WorkbenchSession => ({
  id: chat.id,
  scope_id: chat.place && `avibe::project::${chat.place}`,
  project_id: chat.place,
  title: chat.title,
  agent_id: null,
  agent_name: 'vibey',
  agent_backend: 'vibey',
  agent_variant: null,
  model: null,
  reasoning_effort: null,
  status: 'active',
  visibility: 'foreground',
  pinned: chat.pinned,
  agent_status: chat.agent_status,
  workdir: null,
  native_session_id: chat.native,
  created_at: at(0),
  updated_at: at(0),
  // Not the time the list sorts by: a page that used it would show another order.
  last_active_at: at(0),
  metadata: {},
});

const rowOf = (chat: Chat): TopicWireRow => ({
  ...sessionOf(chat),
  partner: null,
  sentence: chat.sentence,
  sorted_at: chat.at,
  unread: chat.unread,
  capabilities: { can_chat: true, can_move: true, can_edit: true },
});

const sortKey = (chat: Chat) => `${chat.pinned ? 1 : 0} ${chat.at} ${chat.id}`;

export function topicServer({ projects }: { projects: string[] }) {
  const chats = new Map<string, Chat>();
  const shared = new Set<string>();
  const handlers = new Set<WorkbenchEventHandlers>();
  const requests: Request[] = [];
  const server = { projects, holding: false, failing: null as Error | null };

  const inPlace = (place: TopicPlace) =>
    [...chats.values()].filter((chat) => chat.place === place).sort((a, b) => (sortKey(a) < sortKey(b) ? 1 : -1));
  const unreadOf = (list: Chat[]) => list.reduce((sum, chat) => sum + chat.unread, 0);
  const pageOf = (place: TopicPlace, limit: number, cursor?: string | null): Page => {
    const rest = inPlace(place).filter((chat) => !cursor || sortKey(chat) < cursor);
    const rows = rest.slice(0, limit);
    return {
      rows: rows.map(rowOf),
      next: rest.length > limit ? sortKey(rows[rows.length - 1]) : null,
      unread_rest: unreadOf(rest.slice(limit)),
    };
  };
  const unreadPlaces = () => Object.fromEntries([...chats.values()].filter((chat) => chat.unread > 0).map((chat) => [chat.id, chat.place]));

  /** Answer with what the server holds now, and deliver it when it is let go. */
  const ask = <T,>(what: Request['what'], detail: string, answer: () => T): Promise<T> => {
    const failure = server.failing;
    let settled: () => Promise<T>;
    try {
      const value = failure ? null : structuredClone(answer());
      settled = failure ? () => Promise.reject(failure) : () => Promise.resolve(value as T);
    } catch (error) {
      settled = () => Promise.reject(error);
    }
    return new Promise((resolve, reject) => {
      const request: Request = {
        what, detail, release: () => void (request.fail ? Promise.reject(request.fail) : settled()).then(resolve, reject),
      };
      requests.push(request);
      if (!server.holding) request.release();
    });
  };

  const tell = (send: (to: WorkbenchEventHandlers) => void) => {
    for (const handler of handlers) send(handler);
  };

  const api = {
    readTopicList: vi.fn((open: readonly { place: TopicPlace; length: number }[]) =>
      ask('list', open.map(({ place, length }) => `${place ?? 'root'}:${length}`).join(' '), (): TopicListAnswer => {
        const lengthOf = (place: TopicPlace) => open.find((entry) => entry.place === place)?.length;
        return {
          root: { ...pageOf(null, lengthOf(null) ?? 8), total: inPlace(null).length, unread: unreadOf(inPlace(null)) },
          projects: server.projects.map((id) => ({ ...projectOf(id), total: inPlace(id).length, unread: unreadOf(inPlace(id)) })),
          open: Object.fromEntries(server.projects.filter((id) => lengthOf(id)).map((id) => [id, pageOf(id, lengthOf(id)!)])),
          unread_projects: unreadPlaces(),
        };
      })),
    readTopicPage: vi.fn(({ place, cursor, limit }: { place: TopicPlace; cursor?: string | null; limit: number }) =>
      ask('page', `${place ?? 'root'}:${limit}${cursor ? ' on' : ''}`, (): TopicPageAnswer => ({
        ...pageOf(place, limit, cursor), total: inPlace(place).length, unread: unreadOf(inPlace(place)),
      }))),
    readPartnerTopicsPage: vi.fn(
      ({ partner, cursor, limit = 3 }: { partner: string; cursor?: string | null; limit?: number }) =>
        ask('page', `partner:${partner}:${limit}${cursor ? ' on' : ''}`, (): PartnerTopicsPageAnswer => ({
          rows: [],
          next: null,
        })),
    ),
    searchTopicList: vi.fn(({ q = '', limit = 12, exclude }: TopicSearchParams = {}) =>
      ask('search', `${q}:${limit}${exclude ? ` -${exclude}` : ''}`, (): TopicSearchAnswer => {
        const needle = q.trim().toLowerCase();
        const allowed = new Set<TopicPlace>([null, ...server.projects]);
        const rows = [...chats.values()]
          .filter((chat) => allowed.has(chat.place) && chat.id !== exclude)
          .filter((chat) => !needle || chat.title.toLowerCase().includes(needle))
          .sort((a, b) => (sortKey(a) < sortKey(b) ? 1 : -1))
          .slice(0, limit)
          .map((chat) => ({
            id: chat.id,
            title: chat.title || null,
            pinned: chat.pinned,
            sorted_at: chat.at,
            partner: null,
            agent_backend: 'vibey',
          }));
        return { rows };
      })),
    readTopicRow: vi.fn((id: string) => ask('row', id, () => (chats.has(id) ? rowOf(chats.get(id)!) : null))),
    moveSession: vi.fn((id: string, place: TopicPlace, { confirmShared = false }: { confirmShared?: boolean } = {}) =>
      ask('move', `${id} ${place ?? 'root'}${confirmShared ? ' confirmed' : ''}`, () => {
        const chat = chats.get(id);
        if (!chat) throw new ApiError('gone', 404, 'not_found');
        if (place && !server.projects.includes(place)) throw new ApiError('archived', 409, 'project_archived');
        if (place && shared.has(place) && !confirmShared) throw new ApiError('shared', 409, 'project_shared');
        chat.place = place;
        return rowOf(chat);
      })),
    connectWorkbenchEvents: (next: WorkbenchEventHandlers) => {
      handlers.add(next);
      return () => handlers.delete(next);
    },
  };

  return {
    api, chats, shared, requests, server, tell,
    /** Lose the answer of a request that is held. */
    failNext(request: Request, error: Error) {
      request.fail = error;
    },
    /** The requests so far, as `what detail`. */
    asked: () => requests.map(({ what, detail }) => `${what} ${detail}`),
    put(id: string, chat: Partial<Omit<Chat, 'id'>> = {}): Chat {
      const made: Chat = { id, title: `Topic ${id}`, place: null, pinned: false, at: at(0), sentence: null, unread: 0, agent_status: 'idle', native: `native-${id}`, ...chat };
      chats.set(id, made);
      return made;
    },
    /** A new answer, or with a higher revision of the same message a rewrite. */
    answer(id: string, seconds: number, text: string, { message = `${id}-${seconds}`, revision, unread = 0 }: {
      message?: string; revision?: number; unread?: number;
    } = {}) {
      const chat = chats.get(id)!;
      const sentence: TopicSentence = { text, message_id: message, at: at(seconds), ...(revision === undefined ? {} : { revision }) };
      Object.assign(chat, { sentence, at: at(seconds), unread: chat.unread + unread });
      return this.inboxEvent(id);
    },
    /** The Inbox event for the chat as it is now; sent when it is called. */
    inboxEvent(id: string) {
      const chat = structuredClone(chats.get(id)!);
      return () => tell((to) => to.onInboxSessionUpdated?.({
        session_id: id, scope_id: chat.place && `avibe::project::${chat.place}`, project_id: chat.place, project_name: null,
        title: chat.title, last_activity_at: chat.at, last_message_author: 'agent',
        preview_text: chat.sentence?.text ?? '', preview_at: chat.sentence?.at ?? null,
        unread_count: chat.unread, unread: chat.unread > 0, sentence: chat.sentence, sorted_at: chat.at,
      }));
    },
    /** Move a chat as another window would, and say so. */
    movedElsewhere(id: string, to: TopicPlace) {
      const chat = chats.get(id)!;
      const from = chat.place;
      chat.place = to;
      return () => tell((handler) => handler.onSessionActivity?.({
        session_id: id, scope_id: to && `avibe::project::${to}`, event: 'moved', project_id: to, previous_project_id: from,
      }));
    },
    activity(id: string, event: string, more: Record<string, unknown> = {}) {
      const place = chats.get(id)?.place ?? null;
      tell((handler) => handler.onSessionActivity?.({
        session_id: id, scope_id: place && `avibe::project::${place}`, event, project_id: place, ...more,
      }));
    },
    unreadEvent() {
      const all = Object.fromEntries([...chats.values()].filter((chat) => chat.unread > 0).map((chat) => [chat.id, chat.unread]));
      tell((handler) => handler.onInboxUnreadChanged?.({ unread_counts: {}, unread_by_session: all, unread_projects: unreadPlaces() }));
    },
  };
}
