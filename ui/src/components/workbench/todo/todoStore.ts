// Shared to-dos (待办) and personal saved messages (收藏) store.
// Authoritative state comes from GET /api/todos and GET /api/keeps. Every user action applies
// immediately as an optimistic overlay, serializes per target key so an older response never
// overwrites a newer act (mirroring lib/reactions.ts), and quietly reverts on server refusal.
import type {
  AnswerEndTopicResult,
  ArchiveUnavailableSummary,
  KeepItem,
  KeepsResult,
  PutKeepRequest,
  PutKeepResult,
  PutTodoRequest,
  PutTodoResult,
  StruckTodoItem,
  TodoHurry,
  TodoItem,
  TodosResult,
  TodoWords,
  WorkbenchMessage,
} from '../../../lib/apiClient/types';
import { ApiError } from '../../../lib/apiClient/transport';
import type { Passage } from '../../../lib/letters';
import { keyOf } from '../../../lib/reactions';
import { endTopicChoices, parseEndTopicContent } from './endTopic';

export type ListStatus = 'idle' | 'loading' | 'loaded' | 'failed';
export type TodosStatus = ListStatus | 'forbidden';

export interface TodoStoreSnapshot {
  todos: readonly TodoItem[];
  struckToday: readonly StruckTodoItem[];
  todosStatus: TodosStatus;
  todosLoadedOnce: boolean;
  todosRefreshFailed: boolean;
  todosArchiveUnavailable?: ArchiveUnavailableSummary | null;
  keeps: readonly KeepItem[];
  keepsStatus: ListStatus;
  keepsLoadedOnce: boolean;
  keepsRefreshFailed: boolean;
  keepsArchiveUnavailable?: ArchiveUnavailableSummary | null;
}

export interface TodoStoreApi {
  getTodos: () => Promise<TodosResult>;
  putMessageTodo: (sessionId: string, messageId: string, body: PutTodoRequest) => Promise<PutTodoResult>;
  getKeeps: () => Promise<KeepsResult>;
  putMessageKeep: (sessionId: string, messageId: string, body: PutKeepRequest) => Promise<PutKeepResult>;
  answerEndTopic?: (sessionId: string, messageId: string, choice: string) => Promise<AnswerEndTopicResult>;
  getSessionMessages?: (
    sessionId: string,
    params: { aroundId: string; limit: number; cache: false },
  ) => Promise<{ messages: WorkbenchMessage[] }>;
}

export interface AnswerEndingInput {
  sessionId: string;
  messageId: string;
  answer: 'end' | 'stay';
  /** Exact stored quick-reply label when already known (e.g. from EndTopicCard). */
  choice?: string | null;
}

export interface TodoStoreHooks {
  onTodoError?: (error: unknown) => void;
  onEndingError?: (error: unknown) => void;
  onKeepError?: (error: unknown, keepId?: string) => void;
  now?: () => string;
}

export interface AddTodoInput {
  sessionId: string;
  messageId: string;
  partner: string | null;
  topic: string | null;
  title: string | null;
  agentBackend?: string | null;
  /** Optimistic line shown until the server returns its authoritative `line`. */
  line: string;
  words?: Passage | null;
}

export interface SetKeepInput {
  sessionId: string;
  messageId: string;
  kept: boolean;
  words?: Passage | null;
  /** Original `at` timestamp from GET /api/keeps, passed only on Undo so the row returns at its old time and place. */
  at?: string;
  /** Optimistic item details when saving or restoring a removed item. */
  optimistic?: {
    id?: string;
    partner: string | null;
    topic: string | null;
    title: string | null;
    agent_backend?: string | null;
    line: string;
    at: string;
  };
}

const HURRY_RANK: Record<string, number> = { urgent: 0, null: 1, later: 2 };

/** Waiting message to-dos in server order. Seam: `ending` rows belong to PR D. */
export const waitingTodos = (todos: readonly TodoItem[]): TodoItem[] =>
  todos.filter((each) => each.kind !== 'ending' && !each.answered_at);

/** Answered (pale) message to-dos in server order. */
export const answeredTodos = (todos: readonly TodoItem[]): TodoItem[] =>
  todos.filter((each) => each.kind !== 'ending' && Boolean(each.answered_at));

/** Partner proposals to end a topic in server order. */
export const endingTodos = (todos: readonly TodoItem[]): TodoItem[] =>
  todos.filter((each) => each.kind === 'ending');

/** Rows counted in the To-do tab badge and shown under an empty Unread tab:
 *  waiting message to-dos in server order, plus a lone topic-ending proposal as the last row.
 *  Two or more ending proposals fold under "N topics ready to end" and are neither counted nor shown here. */
export const listedWaitingTodos = (todos: readonly TodoItem[]): TodoItem[] => {
  const waiting = waitingTodos(todos);
  const endings = endingTodos(todos);
  return endings.length === 1 ? [...waiting, endings[0]] : waiting;
};

/** Tab badge count: waiting to-dos, plus 1 when a single ending proposal stands as the last row. */
export const listedTodoCount = (todos: readonly TodoItem[]): number =>
  listedWaitingTodos(todos).length;

/** Today's struck message to-dos in server order (seam: excludes `ending` rows). */
export const struckMessageTodos = (struck: readonly StruckTodoItem[]): StruckTodoItem[] =>
  struck.filter((each) => each.kind !== 'ending');

/** Stable normalized key for a passage, matching server / reactions comparison. */
export const wordsKey = (words: { text: string; nth: number } | null | undefined): string =>
  (words ? keyOf({ text: words.text, nth: words.nth }) : '');

/** Fallback preview for an optimistic add before the server returns its authoritative `line`. */
export function optimisticLineFromText(text: string): string {
  const plain = text
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/[*_`>#]/g, '')
    .split('\n')
    .map((line) => line.trim())
    .find((line) => line !== '') ?? '';
  const end = plain.search(/[。！？!?]/);
  const sentence = end > 4 ? plain.slice(0, end) : plain;
  return sentence.length > 34 ? `${sentence.slice(0, 33)}…` : sentence;
}

export function isStruckTodo(item: TodoItem | StruckTodoItem | null | undefined): item is StruckTodoItem {
  return Boolean(item && 'struck_at' in item && typeof item.struck_at === 'string' && item.struck_at);
}

/** Insert a single optimistic todo into its hurry/answered tier while preserving the relative
 *  order of all other server-ordered rows. */
function insertOptimisticTodo(list: readonly TodoItem[], item: TodoItem): TodoItem[] {
  const without = list.filter((each) => each.id !== item.id);
  if (item.answered_at) {
    // Answered rows sit after all waiting rows, newest answer first.
    const firstAnswered = without.findIndex((each) => Boolean(each.answered_at));
    if (firstAnswered < 0) return [...without, item];
    const itemMs = Date.parse(item.answered_at);
    let idx = firstAnswered;
    while (idx < without.length) {
      const otherMs = Date.parse(without[idx].answered_at ?? '');
      if (Number.isFinite(itemMs) && Number.isFinite(otherMs) && itemMs >= otherMs) break;
      idx += 1;
    }
    return [...without.slice(0, idx), item, ...without.slice(idx)];
  }
  const rank = HURRY_RANK[String(item.hurry)] ?? 1;
  const itemMs = Date.parse(item.at);
  let idx = 0;
  while (idx < without.length) {
    const each = without[idx];
    if (each.answered_at) break;
    const eachRank = HURRY_RANK[String(each.hurry)] ?? 1;
    if (eachRank > rank) break;
    if (eachRank === rank) {
      const eachMs = Date.parse(each.at);
      if (Number.isFinite(itemMs) && Number.isFinite(eachMs) && itemMs < eachMs) break;
    }
    idx += 1;
  }
  return [...without.slice(0, idx), item, ...without.slice(idx)];
}

type TodoOverlay =
  | { kind: 'add'; tap: number; todo: TodoItem }
  | { kind: 'strike'; tap: number; todoId: string; messageId: string; wordsKey: string; struck: StruckTodoItem }
  | { kind: 'putBack'; tap: number; todo: TodoItem }
  | { kind: 'hurry'; tap: number; todo: TodoItem; hurry: TodoHurry }
  | { kind: 'answerEnding'; tap: number; sessionId: string; messageId: string; answer: 'end' | 'stay' };

/** Insert a restored Saved item by its `at` timestamp descending (matching `ORDER BY kept_at DESC`). */
function insertKeepByAt(list: readonly KeepItem[], keep: KeepItem): KeepItem[] {
  const targetMs = Date.parse(keep.at);
  const targetRaw = keep.at;
  const idx = list.findIndex((each) => {
    const eachMs = Date.parse(each.at);
    if (Number.isFinite(targetMs) && Number.isFinite(eachMs) && eachMs !== targetMs) {
      return eachMs < targetMs;
    }
    return each.at < targetRaw;
  });
  if (idx === -1) return [...list, keep];
  return [...list.slice(0, idx), keep, ...list.slice(idx)];
}

type KeepOverlay =
  | { kind: 'add'; tap: number; messageId: string; wordsKey: string; keep: KeepItem; preserveOrder: boolean }
  | { kind: 'remove'; tap: number; messageId: string; wordsKey: string };

type QueueEntry<O> = {
  taps: number;
  latestTap: number;
  latestWaitsTap?: number;
  latestHurryTap?: number;
  overlay: O | null;
  /** Resolved server todo from an earlier queued add on this same key (e.g. add -> strike). */
  resolvedTodo?: TodoItem | null;
  line: Promise<void>;
};

const EMPTY_SNAPSHOT: TodoStoreSnapshot = {
  todos: [],
  struckToday: [],
  todosStatus: 'idle',
  todosLoadedOnce: false,
  todosRefreshFailed: false,
  todosArchiveUnavailable: null,
  keeps: [],
  keepsStatus: 'idle',
  keepsLoadedOnce: false,
  keepsRefreshFailed: false,
  keepsArchiveUnavailable: null,
};

const INERT_API: TodoStoreApi = {
  getTodos: () => Promise.resolve({ todos: [], struck_today: [], server_time: '' }),
  putMessageTodo: () => Promise.resolve({ todo: null, changed: false }),
  getKeeps: () => Promise.resolve({ keeps: [] }),
  putMessageKeep: () => Promise.resolve({ kept: false }),
};

export class TodoStore {
  private readonly api: TodoStoreApi;
  private hooks: TodoStoreHooks;
  private readonly listeners = new Set<() => void>();

  private serverTodos: TodoItem[] = [];
  private serverStruckToday: StruckTodoItem[] = [];
  private todosStatus: TodosStatus = 'idle';
  private todosLoadedOnce = false;
  private todosRefreshFailed = false;
  private todosArchiveUnavailable: ArchiveUnavailableSummary | null = null;
  private todosReadSeq = 0;
  private todosMutationEpoch = 0;
  private todosInFlight = false;
  private todosReadDiscarded = false;
  private todosRefreshTimer: ReturnType<typeof setTimeout> | null = null;

  private serverKeeps: KeepItem[] = [];
  private keepsStatus: ListStatus = 'idle';
  private keepsLoadedOnce = false;
  private keepsRefreshFailed = false;
  private keepsArchiveUnavailable: ArchiveUnavailableSummary | null = null;
  private keepsReadSeq = 0;
  private keepsMutationEpoch = 0;
  private keepsInFlight = false;
  private keepsReadDiscarded = false;
  private keepsRefreshTimer: ReturnType<typeof setTimeout> | null = null;

  private readonly todoQueues = new Map<string, QueueEntry<TodoOverlay>>();
  private readonly keepQueues = new Map<string, QueueEntry<KeepOverlay>>();

  /** Incremented on every authorization reset to fence out detached in-flight writes. */
  private authGen = 0;
  private snapshot: TodoStoreSnapshot = EMPTY_SNAPSHOT;
  private disposed = false;

  constructor(api: TodoStoreApi = INERT_API, hooks: TodoStoreHooks = {}) {
    this.api = api;
    this.hooks = hooks;
  }

  setHooks(hooks: TodoStoreHooks): void {
    this.hooks = hooks;
  }

  private now(): string {
    return this.hooks.now ? this.hooks.now() : new Date().toISOString();
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  getSnapshot = (): TodoStoreSnapshot => this.snapshot;

  activate(): void {
    this.disposed = false;
  }

  dispose(): void {
    this.disposed = true;
    if (this.todosRefreshTimer !== null) {
      clearTimeout(this.todosRefreshTimer);
      this.todosRefreshTimer = null;
    }
    if (this.keepsRefreshTimer !== null) {
      clearTimeout(this.keepsRefreshTimer);
      this.keepsRefreshTimer = null;
    }
  }

  /** Seed server state directly (used by design frames and unit tests). */
  seed(next: Partial<{
    todos: TodoItem[];
    struckToday: StruckTodoItem[];
    todosStatus: TodosStatus;
    todosLoadedOnce: boolean;
    todosRefreshFailed: boolean;
    todosArchiveUnavailable: ArchiveUnavailableSummary | null;
    keeps: KeepItem[];
    keepsStatus: ListStatus;
    keepsLoadedOnce: boolean;
    keepsRefreshFailed: boolean;
    keepsArchiveUnavailable: ArchiveUnavailableSummary | null;
  }>): void {
    if (next.todos !== undefined) this.serverTodos = next.todos;
    if (next.struckToday !== undefined) this.serverStruckToday = next.struckToday;
    if (next.todosStatus !== undefined) this.todosStatus = next.todosStatus;
    if (next.todosLoadedOnce !== undefined) this.todosLoadedOnce = next.todosLoadedOnce;
    if (next.todosRefreshFailed !== undefined) this.todosRefreshFailed = next.todosRefreshFailed;
    if (next.todosArchiveUnavailable !== undefined) this.todosArchiveUnavailable = next.todosArchiveUnavailable;
    if (next.keeps !== undefined) this.serverKeeps = next.keeps;
    if (next.keepsStatus !== undefined) this.keepsStatus = next.keepsStatus;
    if (next.keepsLoadedOnce !== undefined) this.keepsLoadedOnce = next.keepsLoadedOnce;
    if (next.keepsRefreshFailed !== undefined) this.keepsRefreshFailed = next.keepsRefreshFailed;
    if (next.keepsArchiveUnavailable !== undefined) this.keepsArchiveUnavailable = next.keepsArchiveUnavailable;
    this.recompute();
  }

  markTodosForbidden(): void {
    if (this.todosRefreshTimer !== null) {
      clearTimeout(this.todosRefreshTimer);
      this.todosRefreshTimer = null;
    }
    this.todosReadSeq += 1;
    this.todosMutationEpoch += 1;
    this.todosInFlight = false;
    this.todosReadDiscarded = false;
    this.todoQueues.clear();
    this.serverTodos = [];
    this.serverStruckToday = [];
    this.todosStatus = 'forbidden';
    this.todosLoadedOnce = false;
    this.todosRefreshFailed = false;
    this.recompute();
  }

  resetForAuthorizationChange(): void {
    this.authGen += 1;
    if (this.todosRefreshTimer !== null) {
      clearTimeout(this.todosRefreshTimer);
      this.todosRefreshTimer = null;
    }
    if (this.keepsRefreshTimer !== null) {
      clearTimeout(this.keepsRefreshTimer);
      this.keepsRefreshTimer = null;
    }
    this.todosReadSeq += 1;
    this.todosMutationEpoch += 1;
    this.todosInFlight = false;
    this.todosReadDiscarded = false;
    this.keepsReadSeq += 1;
    this.keepsMutationEpoch += 1;
    this.keepsInFlight = false;
    this.keepsReadDiscarded = false;
    this.todoQueues.clear();
    this.keepQueues.clear();
    this.serverTodos = [];
    this.serverStruckToday = [];
    this.todosStatus = 'idle';
    this.todosLoadedOnce = false;
    this.todosRefreshFailed = false;
    this.serverKeeps = [];
    this.keepsStatus = 'idle';
    this.keepsLoadedOnce = false;
    this.keepsRefreshFailed = false;
    this.recompute();
  }

  hasTodoRoom(sessionId: string): boolean {
    return (
      this.snapshot.todos.some((each) => each.session_id === sessionId)
      || this.snapshot.struckToday.some((each) => each.session_id === sessionId)
    );
  }

  hasKeepRoom(sessionId: string): boolean {
    return this.snapshot.keeps.some((each) => each.session_id === sessionId);
  }

  isTodosReadInFlight(): boolean {
    return this.todosInFlight;
  }

  isKeepsReadInFlight(): boolean {
    return this.keepsInFlight;
  }

  /** Whole-message open to-do for `messageId` (words === null), waiting ones first. */
  todoOfMessage(messageId: string): TodoItem | undefined {
    const matches = this.snapshot.todos.filter(
      (each) => each.message_id === messageId && each.kind === 'message' && !each.words,
    );
    return matches.find((each) => !each.answered_at) ?? matches[0];
  }

  /** Open to-do matching `messageId` and a specific passage, waiting ones first. */
  todoOfWords(messageId: string, passage: Passage | null | undefined): TodoItem | undefined {
    if (!passage) return undefined;
    const target = wordsKey(passage);
    const matches = this.snapshot.todos.filter(
      (each) => each.message_id === messageId && each.kind === 'message' && each.words !== null && wordsKey(each.words) === target,
    );
    return matches.find((each) => !each.answered_at) ?? matches[0];
  }

  /** Whole-message saved item for `messageId` (words === null). */
  keepOfMessage(messageId: string): KeepItem | undefined {
    return this.snapshot.keeps.find((each) => each.message_id === messageId && !each.words);
  }

  /** Saved item matching `messageId` and a specific passage. */
  keepOfWords(messageId: string, passage: Passage | null | undefined): KeepItem | undefined {
    if (!passage) return undefined;
    const target = wordsKey(passage);
    return this.snapshot.keeps.find(
      (each) => each.message_id === messageId && each.words !== null && wordsKey(each.words) === target,
    );
  }

  scheduleTodosRefresh(delayMs = 300): void {
    if (this.disposed || this.todosStatus === 'forbidden') return;
    if (this.todosRefreshTimer !== null) return;
    this.todosRefreshTimer = setTimeout(() => {
      this.todosRefreshTimer = null;
      void this.refreshTodos();
    }, delayMs);
  }

  scheduleKeepsRefresh(delayMs = 300): void {
    if (this.disposed) return;
    if (this.keepsRefreshTimer !== null) return;
    this.keepsRefreshTimer = setTimeout(() => {
      this.keepsRefreshTimer = null;
      void this.refreshKeeps();
    }, delayMs);
  }

  async refreshTodos(): Promise<void> {
    if (this.disposed) return;
    if (this.todosRefreshTimer !== null) {
      clearTimeout(this.todosRefreshTimer);
      this.todosRefreshTimer = null;
    }
    const seq = (this.todosReadSeq += 1);
    const startEpoch = this.todosMutationEpoch;
    this.todosInFlight = true;
    if (!this.todosLoadedOnce && this.todosStatus !== 'loading') {
      this.todosStatus = 'loading';
      this.recompute();
    }
    try {
      const result = await this.api.getTodos();
      if (this.disposed || seq !== this.todosReadSeq) return;
      this.todosInFlight = false;
      // A mutation started or settled while this read was in flight: do not overwrite newer state.
      if (startEpoch !== this.todosMutationEpoch) {
        this.todosReadDiscarded = true;
        if (this.todoQueues.size === 0) this.scheduleTodosRefresh(0);
        return;
      }
      this.todosReadDiscarded = false;
      this.serverTodos = result.todos;
      this.serverStruckToday = result.struck_today;
      this.todosArchiveUnavailable = result.archive_unavailable ?? null;
      this.todosStatus = 'loaded';
      this.todosLoadedOnce = true;
      this.todosRefreshFailed = false;
      this.recompute();
    } catch (error) {
      if (this.disposed || seq !== this.todosReadSeq) return;
      this.todosInFlight = false;
      if (error instanceof ApiError && error.status === 403) {
        this.markTodosForbidden();
        return;
      }
      if (this.todosLoadedOnce) {
        this.todosStatus = 'loaded';
        this.todosRefreshFailed = true;
      } else {
        this.todosStatus = 'failed';
        this.todosRefreshFailed = false;
      }
      this.recompute();
    }
  }

  async refreshKeeps(): Promise<void> {
    if (this.disposed) return;
    if (this.keepsRefreshTimer !== null) {
      clearTimeout(this.keepsRefreshTimer);
      this.keepsRefreshTimer = null;
    }
    const seq = (this.keepsReadSeq += 1);
    const startEpoch = this.keepsMutationEpoch;
    this.keepsInFlight = true;
    if (!this.keepsLoadedOnce && this.keepsStatus !== 'loading') {
      this.keepsStatus = 'loading';
      this.recompute();
    }
    try {
      const result = await this.api.getKeeps();
      if (this.disposed || seq !== this.keepsReadSeq) return;
      this.keepsInFlight = false;
      if (startEpoch !== this.keepsMutationEpoch) {
        this.keepsReadDiscarded = true;
        if (this.keepQueues.size === 0) this.scheduleKeepsRefresh(0);
        return;
      }
      this.keepsReadDiscarded = false;
      this.serverKeeps = result.keeps;
      this.keepsArchiveUnavailable = result.archive_unavailable ?? null;
      this.keepsStatus = 'loaded';
      this.keepsLoadedOnce = true;
      this.keepsRefreshFailed = false;
      this.recompute();
    } catch {
      if (this.disposed || seq !== this.keepsReadSeq) return;
      this.keepsInFlight = false;
      if (this.keepsLoadedOnce) {
        this.keepsStatus = 'loaded';
        this.keepsRefreshFailed = true;
      } else {
        this.keepsStatus = 'failed';
        this.keepsRefreshFailed = false;
      }
      this.recompute();
    }
  }

  private todoQueueKeyFor(todo: Pick<TodoItem, 'id' | 'message_id' | 'n' | 'words'>): string {
    // Whole-message add before server assigns `n` shares its queue key with whole-message strike.
    if (todo.n < 0 || (!todo.words && todo.id.startsWith('optimistic:'))) {
      return `msg:${todo.message_id}:${wordsKey(todo.words)}`;
    }
    return `id:${todo.id}`;
  }

  addTodo(input: AddTodoInput): void {
    const passageKey = wordsKey(input.words);
    const existing = this.snapshot.todos.find(
      (each) => each.message_id === input.messageId && each.kind === 'message' && wordsKey(each.words) === passageKey,
    );
    if (existing) return;

    const struckMatch = this.snapshot.struckToday.find(
      (each) => each.message_id === input.messageId && each.kind === 'message' && each.n > 0 && wordsKey(each.words) === passageKey,
    );
    const queueKey = struckMatch
      ? this.todoQueueKeyFor(struckMatch)
      : `msg:${input.messageId}:${passageKey}`;

    // Re-adding a row that was struck today creates a fresh open row on the server (time now,
    // no hurry, not answered, fresh line); only `id` and `n` carry over from the old row.
    const optimistic: TodoItem = {
      id: struckMatch ? struckMatch.id : `optimistic:${input.messageId}:${passageKey}`,
      message_id: input.messageId,
      n: struckMatch ? struckMatch.n : -1,
      session_id: input.sessionId,
      partner: input.partner,
      topic: input.topic,
      title: input.title,
      agent_backend: input.agentBackend ?? null,
      kind: 'message',
      line: input.line,
      words: input.words ? { text: input.words.text, nth: input.words.nth } : null,
      hurry: null,
      by: { kind: 'me' },
      at: this.now(),
      answered_at: null,
      answered_by: null,
    };

    const body: PutTodoRequest = {
      ...(input.words ? { words: { text: input.words.text, nth: input.words.nth } } : {}),
      waits: true,
    };

    this.enqueueTodo(
      queueKey,
      (tap) => ({ kind: 'add', tap, todo: optimistic }),
      async () => this.api.putMessageTodo(input.sessionId, input.messageId, body),
      (result, entry) => {
        if (result.todo && !isStruckTodo(result.todo)) {
          entry.resolvedTodo = result.todo;
          this.applyServerTodo(result.todo);
        }
      },
    );
  }

  strikeTodo(todo: TodoItem): void {
    const queueKey = this.todoQueueKeyFor(todo);
    const struck: StruckTodoItem = {
      ...todo,
      struck_by: { kind: 'me' },
      struck_at: this.now(),
      why: null,
    };

    this.enqueueTodo(
      queueKey,
      (tap) => ({
        kind: 'strike',
        tap,
        todoId: todo.id,
        messageId: todo.message_id,
        wordsKey: wordsKey(todo.words),
        struck,
      }),
      async (entry) => {
        const resolved = entry.resolvedTodo;
        if (todo.n < 0 && !resolved) {
          return { todo: null, changed: false };
        }
        const n = todo.n >= 0 ? todo.n : resolved?.n;
        const body: PutTodoRequest = {
          ...(n !== undefined && n >= 0
            ? { n }
            : todo.words
              ? { words: { text: todo.words.text, nth: todo.words.nth } }
              : {}),
          waits: false,
        };
        return this.api.putMessageTodo(todo.session_id, todo.message_id, body);
      },
      (result) => {
        this.applyServerStruck(todo.id, result.todo);
      },
    );
  }

  putBackTodo(crossed: StruckTodoItem): void {
    if (crossed.struck_by.kind === 'ended' || crossed.kind === 'ending') return;
    const queueKey = this.todoQueueKeyFor(crossed);
    const { struck_by: _by, struck_at: _at, why: _why, ...restored } = crossed;

    this.enqueueTodo(
      queueKey,
      (tap) => ({ kind: 'putBack', tap, todo: restored }),
      async (entry) => {
        const n = crossed.n >= 0 ? crossed.n : entry.resolvedTodo?.n;
        const body: PutTodoRequest = {
          ...(n !== undefined && n >= 0
            ? { n }
            : crossed.words
              ? { words: { text: crossed.words.text, nth: crossed.words.nth } }
              : {}),
          waits: true,
        };
        return this.api.putMessageTodo(crossed.session_id, crossed.message_id, body);
      },
      (result) => {
        if (result.todo && !isStruckTodo(result.todo)) {
          this.applyServerTodo(result.todo);
        }
      },
    );
  }

  setTodoHurry(todo: TodoItem, hurry: TodoHurry): void {
    if (todo.hurry === hurry) return;
    const queueKey = this.todoQueueKeyFor(todo);

    this.enqueueTodo(
      queueKey,
      (tap) => ({ kind: 'hurry', tap, todo, hurry }),
      async (entry) => {
        const n = todo.n >= 0 ? todo.n : entry.resolvedTodo?.n;
        const body: PutTodoRequest = {
          ...(n !== undefined && n >= 0
            ? { n }
            : todo.words
              ? { words: { text: todo.words.text, nth: todo.words.nth } }
              : {}),
          hurry,
        };
        return this.api.putMessageTodo(todo.session_id, todo.message_id, body);
      },
      (result) => {
        if (result.todo && !isStruckTodo(result.todo)) {
          this.applyServerTodo(result.todo);
        }
      },
    );
  }

  async answerEnding(input: AnswerEndingInput): Promise<AnswerEndTopicResult | null> {
    const queueKey = `ending:${input.sessionId}:${input.messageId}`;
    const entry: QueueEntry<TodoOverlay> = this.todoQueues.get(queueKey) ?? {
      taps: 0,
      latestTap: 0,
      overlay: null,
      line: Promise.resolve(),
    };
    this.todoQueues.set(queueKey, entry);
    const gen = this.authGen;
    const tap = (entry.taps += 1);
    entry.latestTap = tap;
    entry.overlay = {
      kind: 'answerEnding',
      tap,
      sessionId: input.sessionId,
      messageId: input.messageId,
      answer: input.answer,
    };
    this.todosMutationEpoch += 1;
    this.recompute();

    let resolved: AnswerEndTopicResult | null = null;
    const run = entry.line.then(async () => {
      if (this.disposed || gen !== this.authGen || this.todoQueues.get(queueKey) !== entry || entry.latestTap !== tap) return;
      let failedError: unknown = null;
      try {
        let choice = input.choice ?? null;
        if (!choice && this.api.getSessionMessages) {
          const page = await this.api.getSessionMessages(input.sessionId, {
            aroundId: input.messageId,
            limit: 1,
            cache: false,
          });
          if (this.disposed || gen !== this.authGen || this.todoQueues.get(queueKey) !== entry) return;
          const msg = page.messages.find((each) => each.id === input.messageId);
          const parsed = parseEndTopicContent(msg?.content);
          if (parsed && typeof parsed.ended === 'boolean') {
            resolved = { outcome: 'already_handled', choice: null };
          } else {
            const choices = endTopicChoices(msg?.content);
            choice = choices ? choices[input.answer === 'end' ? 0 : 1] : null;
          }
        }
        if (!resolved) {
          if (choice && this.api.answerEndTopic) {
            resolved = await this.api.answerEndTopic(input.sessionId, input.messageId, choice);
          } else if (input.answer === 'stay') {
            await this.api.putMessageTodo(input.sessionId, input.messageId, { n: 0, waits: false });
            resolved = { outcome: 'accepted', choice: null };
          } else {
            throw new Error('end_topic_choice_unavailable');
          }
        }
        if (this.disposed || gen !== this.authGen || this.todoQueues.get(queueKey) !== entry) return;
        this.todosMutationEpoch += 1;
        if (resolved.outcome === 'accepted' || resolved.outcome === 'already_handled') {
          this.serverTodos = this.serverTodos.filter(
            (each) =>
              !(each.kind === 'ending' && each.session_id === input.sessionId)
              && !(input.answer === 'end' && resolved?.outcome === 'accepted' && each.session_id === input.sessionId),
          );
        }
      } catch (error) {
        if (this.disposed || gen !== this.authGen || this.todoQueues.get(queueKey) !== entry) return;
        failedError = error;
        this.todosMutationEpoch += 1;
      }
      if (this.disposed || gen !== this.authGen || this.todoQueues.get(queueKey) !== entry || entry.latestTap !== tap) return;
      entry.overlay = null;
      this.todoQueues.delete(queueKey);
      this.recompute();
      if (failedError) {
        if (this.hooks.onEndingError) this.hooks.onEndingError(failedError);
        else this.hooks.onTodoError?.(failedError);
        resolved = null;
        const shouldReconcile =
          (failedError instanceof ApiError && failedError.status === 409)
          || (this.todoQueues.size === 0 && (this.todosReadDiscarded || (!this.todosLoadedOnce && this.todosStatus === 'loading')));
        if (shouldReconcile) {
          this.scheduleTodosRefresh(0);
        }
      } else if (this.todoQueues.size === 0) {
        this.scheduleTodosRefresh(0);
      }
    });
    entry.line = run;
    await run;
    return resolved;
  }

  setKeep(input: SetKeepInput): void {
    const passageKey = wordsKey(input.words);
    const queueKey = `keep:${input.messageId}:${passageKey}`;
    const existing = this.snapshot.keeps.find(
      (each) => each.message_id === input.messageId && wordsKey(each.words) === passageKey,
    );
    const keepId = input.optimistic?.id ?? existing?.id ?? `optimistic-keep:${input.messageId}:${passageKey}`;
    const words: TodoWords | null = input.words ? { text: input.words.text, nth: input.words.nth } : null;

    const restoreAt = input.kept && typeof input.at === 'string' && input.at ? input.at : undefined;
    const optimisticKeep: KeepItem = {
      id: keepId,
      message_id: input.messageId,
      session_id: input.sessionId,
      partner: input.optimistic?.partner ?? existing?.partner ?? null,
      topic: input.optimistic?.topic ?? existing?.topic ?? null,
      title: input.optimistic?.title ?? existing?.title ?? null,
      ...(input.optimistic?.agent_backend !== undefined
        ? { agent_backend: input.optimistic.agent_backend }
        : existing?.agent_backend !== undefined
          ? { agent_backend: existing.agent_backend }
          : {}),
      line: input.optimistic?.line ?? existing?.line ?? '',
      words,
      at: restoreAt ?? input.optimistic?.at ?? existing?.at ?? this.now(),
    };

    const entry: QueueEntry<KeepOverlay> = this.keepQueues.get(queueKey) ?? {
      taps: 0,
      latestTap: 0,
      overlay: null,
      line: Promise.resolve(),
    };
    this.keepQueues.set(queueKey, entry);
    const gen = this.authGen;
    const tap = (entry.taps += 1);
    entry.latestTap = tap;
    entry.overlay = input.kept
      ? {
          kind: 'add',
          tap,
          messageId: input.messageId,
          wordsKey: passageKey,
          keep: optimisticKeep,
          preserveOrder: Boolean(restoreAt),
        }
      : {
          kind: 'remove',
          tap,
          messageId: input.messageId,
          wordsKey: passageKey,
        };
    this.keepsMutationEpoch += 1;
    this.recompute();

    entry.line = entry.line.then(async () => {
      if (this.disposed || gen !== this.authGen || this.keepQueues.get(queueKey) !== entry) return;
      if (entry.latestTap !== tap) return;
      let failedError: unknown = null;
      try {
        const res = await this.api.putMessageKeep(input.sessionId, input.messageId, {
          ...(input.words ? { words: { text: input.words.text, nth: input.words.nth } } : {}),
          kept: input.kept,
          ...(restoreAt ? { at: restoreAt } : {}),
        });
        if (this.disposed || gen !== this.authGen || this.keepQueues.get(queueKey) !== entry) return;
        this.keepsMutationEpoch += 1;
        // Always apply each confirmed serialized server write to the base list while any newer
        // optimistic overlay stays on top — so if a newer tap (e.g. Undo) fails, rollback lands
        // on the last confirmed server state rather than pre-delete state.
        if (res.kept) {
          const without = this.serverKeeps.filter(
            (each) => !(each.message_id === input.messageId && wordsKey(each.words) === passageKey),
          );
          this.serverKeeps = restoreAt ? insertKeepByAt(without, optimisticKeep) : [optimisticKeep, ...without];
        } else {
          this.serverKeeps = this.serverKeeps.filter(
            (each) => !(each.message_id === input.messageId && wordsKey(each.words) === passageKey),
          );
        }
      } catch (error) {
        if (this.disposed || gen !== this.authGen || this.keepQueues.get(queueKey) !== entry) return;
        failedError = error;
        this.keepsMutationEpoch += 1;
      }
      if (this.disposed || gen !== this.authGen || this.keepQueues.get(queueKey) !== entry) return;
      if (entry.latestTap !== tap) return;
      entry.overlay = null;
      this.keepQueues.delete(queueKey);
      this.recompute();
      if (failedError) {
        this.hooks.onKeepError?.(failedError, keepId);
        // Retry any read that was discarded while this mutation was in flight so initial load never stalls.
        if (this.keepQueues.size === 0 && (this.keepsReadDiscarded || (!this.keepsLoadedOnce && this.keepsStatus === 'loading'))) {
          this.scheduleKeepsRefresh(0);
        }
      } else {
        // Reconcile server-assigned id, line, and ordering once writes settle.
        if (this.keepQueues.size === 0) this.scheduleKeepsRefresh(0);
      }
    });
  }

  private enqueueTodo(
    queueKey: string,
    makeOverlay: (tap: number) => TodoOverlay,
    send: (entry: QueueEntry<TodoOverlay>) => Promise<PutTodoResult>,
    onSaved: (result: PutTodoResult, entry: QueueEntry<TodoOverlay>) => void,
  ): void {
    const entry: QueueEntry<TodoOverlay> = this.todoQueues.get(queueKey) ?? {
      taps: 0,
      latestTap: 0,
      overlay: null,
      line: Promise.resolve(),
    };
    this.todoQueues.set(queueKey, entry);
    const gen = this.authGen;
    const tap = (entry.taps += 1);
    const op = makeOverlay(tap);
    entry.latestTap = tap;
    if (op.kind === 'hurry') entry.latestHurryTap = tap;
    if (op.kind === 'strike' || op.kind === 'putBack') entry.latestWaitsTap = tap;
    entry.overlay = op;
    this.todosMutationEpoch += 1;
    this.recompute();

    entry.line = entry.line.then(async () => {
      if (this.disposed || gen !== this.authGen || this.todoQueues.get(queueKey) !== entry) return;
      // Coalesce superseded taps only within the same state dimension (`hurry` vs `waits`),
      // so a queued `putBack` is never skipped by a following `hurry`, and `add` always runs
      // to resolve the server-assigned `n`.
      if (op.kind === 'hurry' && entry.latestHurryTap !== tap) return;
      if ((op.kind === 'strike' || op.kind === 'putBack') && entry.latestWaitsTap !== tap) return;

      let failedError: unknown = null;
      try {
        const result = await send(entry);
        if (this.disposed || gen !== this.authGen || this.todoQueues.get(queueKey) !== entry) return;
        this.todosMutationEpoch += 1;
        if (entry.latestTap === tap || result.todo) {
          onSaved(result, entry);
        }
      } catch (error) {
        if (this.disposed || gen !== this.authGen || this.todoQueues.get(queueKey) !== entry) return;
        failedError = error;
        this.todosMutationEpoch += 1;
      }
      if (this.disposed || gen !== this.authGen || this.todoQueues.get(queueKey) !== entry) return;
      if (entry.latestTap !== tap) return;
      entry.overlay = null;
      this.todoQueues.delete(queueKey);
      this.recompute();
      if (failedError) {
        this.hooks.onTodoError?.(failedError);
        const shouldReconcile =
          (failedError instanceof ApiError && failedError.status === 409)
          || (this.todoQueues.size === 0 && (this.todosReadDiscarded || (!this.todosLoadedOnce && this.todosStatus === 'loading')));
        if (shouldReconcile) {
          this.scheduleTodosRefresh(0);
        }
      } else if (this.todoQueues.size === 0) {
        // Re-read authoritative server order and `line` once in-flight writes settle.
        this.scheduleTodosRefresh(0);
      }
    });
  }

  private applyServerTodo(todo: TodoItem): void {
    this.serverStruckToday = this.serverStruckToday.filter((each) => each.id !== todo.id);
    const existingIdx = this.serverTodos.findIndex((each) => each.id === todo.id);
    if (existingIdx >= 0 && this.serverTodos[existingIdx].hurry === todo.hurry) {
      const next = this.serverTodos.slice();
      next[existingIdx] = todo;
      this.serverTodos = next;
    } else {
      this.serverTodos = insertOptimisticTodo(this.serverTodos, todo);
    }
  }

  private applyServerStruck(todoId: string, returned: TodoItem | StruckTodoItem | null): void {
    this.serverTodos = this.serverTodos.filter((each) => each.id !== todoId && (!returned || each.id !== returned.id));
    if (isStruckTodo(returned)) {
      this.serverStruckToday = [
        returned,
        ...this.serverStruckToday.filter((each) => each.id !== returned.id && each.id !== todoId),
      ];
    }
  }

  private recompute(): void {
    let todos: TodoItem[] = this.serverTodos;
    let struckToday: StruckTodoItem[] = this.serverStruckToday;

    if (this.todoQueues.size > 0) {
      todos = this.serverTodos.slice();
      struckToday = this.serverStruckToday.slice();
      for (const entry of this.todoQueues.values()) {
        const op = entry.overlay;
        if (!op) continue;
        if (op.kind === 'add') {
          const pKey = wordsKey(op.todo.words);
          struckToday = struckToday.filter(
            (each) => !(each.id === op.todo.id || (each.message_id === op.todo.message_id && wordsKey(each.words) === pKey)),
          );
          if (!todos.some((each) => each.id === op.todo.id || (each.message_id === op.todo.message_id && wordsKey(each.words) === pKey))) {
            todos = insertOptimisticTodo(todos, op.todo);
          }
        } else if (op.kind === 'strike') {
          todos = todos.filter(
            (each) => !(each.id === op.todoId || (op.todoId.startsWith('optimistic:') && each.message_id === op.messageId && wordsKey(each.words) === op.wordsKey)),
          );
          struckToday = [
            op.struck,
            ...struckToday.filter((each) => each.id !== op.struck.id),
          ];
        } else if (op.kind === 'putBack') {
          struckToday = struckToday.filter((each) => each.id !== op.todo.id);
          if (!todos.some((each) => each.id === op.todo.id)) {
            todos = insertOptimisticTodo(todos, op.todo);
          }
        } else if (op.kind === 'hurry') {
          const pKey = wordsKey(op.todo.words);
          const isOptimistic = op.todo.id.startsWith('optimistic:');
          struckToday = struckToday.filter(
            (each) => !(each.id === op.todo.id || (isOptimistic && each.message_id === op.todo.message_id && wordsKey(each.words) === pKey)),
          );
          const current = todos.find(
            (each) => each.id === op.todo.id || (isOptimistic && each.message_id === op.todo.message_id && wordsKey(each.words) === pKey),
          );
          todos = insertOptimisticTodo(todos, { ...(current ?? op.todo), hurry: op.hurry });
        } else if (op.kind === 'answerEnding') {
          todos = todos.filter(
            (each) =>
              !(each.kind === 'ending' && each.session_id === op.sessionId)
              && !(op.answer === 'end' && each.session_id === op.sessionId),
          );
        }
      }
    }

    let keeps: KeepItem[] = this.serverKeeps;
    if (this.keepQueues.size > 0) {
      keeps = this.serverKeeps.slice();
      for (const entry of this.keepQueues.values()) {
        const op = entry.overlay;
        if (!op) continue;
        const matches = (each: KeepItem) => each.message_id === op.messageId && wordsKey(each.words) === op.wordsKey;
        if (op.kind === 'remove') {
          keeps = keeps.filter((each) => !matches(each));
        } else {
          const without = keeps.filter((each) => !matches(each));
          keeps = op.preserveOrder ? insertKeepByAt(without, op.keep) : [op.keep, ...without];
        }
      }
    }

    this.snapshot = {
      todos,
      struckToday,
      todosStatus: this.todosStatus,
      todosLoadedOnce: this.todosLoadedOnce,
      todosRefreshFailed: this.todosRefreshFailed,
      todosArchiveUnavailable: this.todosArchiveUnavailable,
      keeps,
      keepsStatus: this.keepsStatus,
      keepsLoadedOnce: this.keepsLoadedOnce,
      keepsRefreshFailed: this.keepsRefreshFailed,
      keepsArchiveUnavailable: this.keepsArchiveUnavailable,
    };

    for (const listener of [...this.listeners]) listener();
  }
}

export const INERT_TODO_STORE = new TodoStore(INERT_API);
