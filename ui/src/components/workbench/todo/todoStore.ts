// SCRATCH (the 待办 lab), never merged. What a real build keeps on the server is kept in the page here: the
// things that wait for him, what was crossed out today, and what he keeps for himself (收藏).
import { useSyncExternalStore } from 'react';

import type { Passage } from '../../../lib/letters';

/** 急, nothing, 不急. */
export type Hurry = 'urgent' | 'later' | null;
/** A message that waits for him, a partner's proposal to end a topic, an approval that waits. */
export type TodoKind = 'message' | 'ending' | 'approval';

export interface Todo {
  id: string;
  kind: TodoKind;
  /** What he is to do, one line. */
  what: string;
  sessionId: string;
  messageId: string | null;
  /** The topic's title; null in a partner's main chat. */
  topic: string | null;
  /** The partner's handle. */
  partner: string;
  by: 'you' | 'partner';
  at: string;
  hurry: Hurry;
  /** He pressed one of its buttons or answered it. That does not settle the matter ("let me think" is an
   *  answer too): the row stays, pale, below all that still waits, until the partner strikes it or asks on. */
  answeredAt?: string | null;
  /** He chose some of the message's words: they are the row's line, and light up once when the row is opened. */
  words?: { text: string; passage: Passage | null };
  /** A proposal to end a topic: the one sentence the partner wrote itself, what came of the matter. */
  note?: string;
  /** Made up for the walk-through: it stands under a 演示 label. */
  staged?: boolean;
}

export interface Crossed extends Todo {
  /** `ended`: its topic was ended. Nothing is struck because he answered: only he or the partner strikes. */
  crossedBy: 'you' | 'partner' | 'ended';
  crossedAt: string;
  /** The partner's reason, in its words. */
  why?: string;
}

/** A message he keeps to find it again. His alone: no partner hears of it. */
export interface Kept {
  messageId: string;
  sessionId: string;
  text: string;
  partner: string | null;
  topic: string | null;
  at: string;
  /** He chose some of the message's words: they are the line, and light up once when it is opened. */
  words?: { text: string; passage: Passage | null };
}

/** How 急 looks in a row: a word in warm ink, or the product's small tag. */
export type HurryForm = 'word' | 'chip';

export interface TodoState {
  todos: Todo[];
  crossed: Crossed[];
  kept: Kept[];
  form: HurryForm;
  /** His answer to a proposal to end a topic and when he gave it, by the message that carries the card. */
  endings: Record<string, { answer: 'end' | 'stay'; at: string }>;
}

let state: TodoState = { todos: [], crossed: [], kept: [], form: 'word', endings: {} };
const listeners = new Set<() => void>();
const set = (next: Partial<TodoState>) => {
  state = { ...state, ...next };
  for (const listener of [...listeners]) listener();
};
const now = () => new Date().toISOString();

const RANK: Record<string, number> = { urgent: 0, null: 1, later: 2 };
/** 急 on top, 不急 last; within one degree, what has waited longest first. A proposal to end a topic is no thing to do. */
export const waiting = (todos: readonly Todo[]) =>
  todos
    .filter((each) => each.kind !== 'ending' && !each.answeredAt)
    .slice()
    .sort((a, b) => RANK[String(a.hurry)] - RANK[String(b.hurry)] || Date.parse(a.at) - Date.parse(b.at));
/** What he has answered and nobody has struck yet: below all that waits, the newest answer first. */
export const answeredOnes = (todos: readonly Todo[]) =>
  todos
    .filter((each) => each.kind !== 'ending' && Boolean(each.answeredAt))
    .slice()
    .sort((a, b) => Date.parse(b.answeredAt ?? '') - Date.parse(a.answeredAt ?? ''));
export const endings = (todos: readonly Todo[]) =>
  todos.filter((each) => each.kind === 'ending').slice().sort((a, b) => Date.parse(a.at) - Date.parse(b.at));
/** The number beside the tab: the rows of the list. One proposal to end a topic is its last row; several stand in a line of their own. */
export const listed = (todos: readonly Todo[]) => waiting(todos).length + (endings(todos).length === 1 ? 1 : 0);

/** The first sentence of a message, without its Markdown: what a row says of it. */
export function firstWords(text: string): string {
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

export const todoStore = {
  subscribe(listener: () => void) {
    listeners.add(listener);
    return () => listeners.delete(listener);
  },
  get: () => state,
  seed(next: Partial<TodoState>) {
    set(next);
  },
  setForm(form: HurryForm) {
    set({ form });
  },
  /** The message itself as a thing to do; words chosen from it are rows of their own. */
  of(messageId: string): Todo | undefined {
    return state.todos.find((each) => each.messageId === messageId && each.kind === 'message' && !each.words);
  },
  /** The message itself, kept; words chosen from it are lines of their own. */
  keptOf(messageId: string): Kept | undefined {
    return state.kept.find((each) => each.messageId === messageId && !each.words);
  },
  keptWords(messageId: string, text: string): Kept | undefined {
    return state.kept.find((each) => each.messageId === messageId && each.words?.text === text);
  },
  /** He adds a message himself, or some of its words: several from one message are several rows. */
  add(todo: Omit<Todo, 'id' | 'by' | 'at' | 'hurry' | 'kind'>) {
    const same = (each: Todo) => each.messageId === todo.messageId && each.kind === 'message' && (each.words?.text ?? null) === (todo.words?.text ?? null);
    if (todo.messageId && state.todos.some(same)) return;
    set({ todos: [...state.todos, { ...todo, id: `todo_${Date.now().toString(36)}${state.todos.length}`, kind: 'message', by: 'you', at: now(), hurry: null }] });
  },
  cross(id: string, by: Crossed['crossedBy'], why?: string) {
    const todo = state.todos.find((each) => each.id === id);
    if (!todo) return;
    set({
      todos: state.todos.filter((each) => each.id !== id),
      crossed: [{ ...todo, crossedBy: by, crossedAt: now(), why }, ...state.crossed],
    });
  },
  /** He answered the message, or pressed one of its buttons: what hung on it stays, and says that he answered. */
  answered(messageId: string) {
    const at = now();
    set({ todos: state.todos.map((each) => (each.messageId === messageId && each.kind !== 'ending' && !each.answeredAt ? { ...each, answeredAt: at } : each)) });
  },
  putBack(id: string) {
    const crossed = state.crossed.find((each) => each.id === id);
    if (!crossed) return;
    const { crossedBy: _by, crossedAt: _at, why: _why, ...todo } = crossed;
    set({ crossed: state.crossed.filter((each) => each.id !== id), todos: [...state.todos, todo] });
  },
  setHurry(id: string, hurry: Hurry) {
    set({ todos: state.todos.map((each) => (each.id === id ? { ...each, hurry } : each)) });
  },
  /** Kept, or taken back: the message itself, or these words of it. */
  toggleKept(kept: Kept) {
    const same = (each: Kept) => each.messageId === kept.messageId && (each.words?.text ?? null) === (kept.words?.text ?? null);
    set({ kept: state.kept.some(same) ? state.kept.filter((each) => !same(each)) : [{ ...kept }, ...state.kept] });
  },
  /** His answer to the card 「结束这个话题？」: either way the proposal is settled and leaves the list.
   *  Ending the topic takes along what still waited in it. */
  answerEnding(messageId: string, answer: 'end' | 'stay') {
    const isProposal = (each: Todo) => each.messageId === messageId && each.kind === 'ending';
    const proposal = state.todos.find(isProposal) ?? state.crossed.find(isProposal);
    set({ endings: { ...state.endings, [messageId]: { answer, at: now() } } });
    if (!proposal) return;
    todoStore.cross(proposal.id, 'you');
    if (answer !== 'end') return;
    for (const each of state.todos.filter((todo) => todo.sessionId === proposal.sessionId)) todoStore.cross(each.id, 'ended');
  },
  /** 「撤销」 after 结束: the topic is back, with the proposal and with what waited in it. */
  undoEnding(messageId: string) {
    const { [messageId]: _gone, ...rest } = state.endings;
    const proposal = state.crossed.find((each) => each.messageId === messageId && each.kind === 'ending');
    set({ endings: rest });
    if (!proposal) return;
    for (const each of state.crossed.filter((gone) => gone.sessionId === proposal.sessionId && gone.crossedBy === 'ended')) todoStore.putBack(each.id);
    todoStore.putBack(proposal.id);
  },
};

export function useTodos(): TodoState {
  return useSyncExternalStore(todoStore.subscribe, todoStore.get);
}

/** The words of the lab, in one place: they are Product's to change. */
export const WORDS = {
  tab: '待办',
  empty: '都办完了。',
  urgent: '急',
  later: '不急',
  plain: '平常',
  cross: '划掉',
  crossedToday: '今天划掉的',
  putBack: '放回来',
  byYou: '你划掉的',
  answered: '你回过了',
  byEnding: '话题结束了',
  byPartner: (name: string) => `${name}划掉的`,
  endTopic: '结束这个话题？',
  /** In the list, where the row stands alone: which topic. */
  endOne: (topic: string) => `结束「${topic}」？`,
  end: '结束',
  stay: '还要聊',
  ended: '已结束',
  stays: '还要聊',
  endings: (count: number) => `${count} 个话题可以结束`,
  add: '待办',
  keep: '收藏',
  unkeep: '取消收藏',
  kept: '收藏',
  hurryTitle: '着急程度',
  staged: '演示',
  more: '更多',
  mainChat: '主对话',
};
