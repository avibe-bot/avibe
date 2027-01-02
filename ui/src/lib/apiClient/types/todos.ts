// Shared to-dos (待办) and personal saved messages (收藏) wire types.
// Binding shape: GET /api/todos, PUT /api/sessions/<room>/messages/<message_id>/todo,
// GET /api/keeps, PUT /api/sessions/<room>/messages/<message_id>/keep.

export type ArchiveUnavailableSummary = {
  code: 'archive_unavailable';
  affected_session_ids: string[];
  recovery_action: string;
};

export type TodoHurry = 'urgent' | 'later' | null;

/** `ending` comes with PR D; PR B keeps the type seam and ignores `ending` rows. */
export type TodoKind = 'message' | 'ending';

export type TodoWho =
  | { kind: 'me' }
  | { kind: 'partner' }
  | { kind: 'owner' }
  | { kind: 'other' }
  | { kind: 'person'; name: string };

export type TodoStruckBy = TodoWho | { kind: 'ended' };

export type TodoWords = {
  text: string;
  nth: number;
  of?: number;
  /** False when the message changed and these words no longer stand there; missing means true. */
  stands?: boolean;
};

export type TodoItem = {
  id: string;
  message_id: string;
  n: number;
  session_id: string;
  /** The partner whose chat or topic it stands in; null in an ordinary chat. */
  partner?: string | null;
  topic?: string | null;
  /** The chat's title, which names an ordinary chat's row, and the program that answers there, for its face. */
  title?: string | null;
  agent_backend?: string | null;
  kind?: TodoKind;
  line: string | null;
  words?: TodoWords | null;
  hurry?: TodoHurry;
  by?: TodoWho;
  at: string;
  answered_at?: string | null;
  answered_by?: TodoWho | null;
  /** Partner's one-sentence summary for `kind: 'ending'` rows. */
  note?: string | null;
  archive_unavailable?: boolean;
};

export type EndTopicContent = {
  why: string;
  ended?: boolean;
  at?: string;
};

export type AnswerEndTopicResult = {
  outcome: 'accepted' | 'already_handled' | 'stale';
  choice: string | null;
  /** Per-archive undo token returned on an accepted End answer, passed to `restoreSession`. */
  undo_token?: string | null;
};

export type StruckTodoItem = TodoItem & {
  struck_by: TodoStruckBy;
  struck_at: string;
  why: string | null;
};

export type TodosResult = {
  todos: TodoItem[];
  struck_today: StruckTodoItem[];
  server_time: string;
  archive_unavailable?: ArchiveUnavailableSummary | null;
};

export type PutTodoRequest = {
  n?: number;
  words?: { text: string; nth: number };
  waits?: boolean;
  hurry?: TodoHurry;
};

export type PutTodoResult = {
  todo: TodoItem | StruckTodoItem | null;
  changed: boolean;
};

export type KeepItem = {
  id: string;
  message_id: string;
  session_id?: string | null;
  partner?: string | null;
  topic?: string | null;
  title?: string | null;
  agent_backend?: string | null;
  line: string | null;
  words?: TodoWords | null;
  at: string;
  archive_unavailable?: boolean;
  not_found?: boolean;
};

export type KeepsResult = {
  keeps: KeepItem[];
  archive_unavailable?: ArchiveUnavailableSummary | null;
};

export type PutKeepRequest = {
  words?: { text: string; nth: number };
  kept: boolean;
  /** Original `at` timestamp from GET /api/keeps, sent only on Undo to restore position and time. */
  at?: string;
};

export type PutKeepResult = {
  kept: boolean;
};
