// The Inbox's tab. Whoever comes to the Inbox stands on Unread: from another page, a fresh start, a
// reload (owner, 2026-12-29). While they are there it changes when they tap it and never otherwise:
// not when the last unread conversation is read, not after a while away (owner, 2026-12-27). Going
// back to a visit finds the tab it was left on, so the tab belongs to that visit's history entry and
// lives as long as the page does, never in the browser's storage.
export type InboxFilter = 'unread' | 'all' | 'todo';

const tabs = new Map<string, InboxFilter>();

// 「待办」 under a message opens the Inbox on its To-do tab, with that row in sight (owner, 2027-01-02). The press is known
// by the state of the history entry and remembered here alone: after a reload the visit stands on Unread like any other.
const presses = new Map<string, { todoId: string; shown: boolean }>();

/** What the history entry carries to the Inbox for a press on 「待办」. */
export function seekTodo(todoId: string): { inboxTodo: string } {
  const press = `${Date.now()}-${presses.size}`;
  presses.set(press, { todoId, shown: false });
  return { inboxTodo: press };
}

const pressOf = (state: unknown) => presses.get((state as { inboxTodo?: string } | null)?.inboxTodo ?? '');

/** The row still to be brought into sight, if any. Coming back to the visit finds the place it was left at. */
export function todoToShow(state: unknown): string | null {
  const press = pressOf(state);
  return press && !press.shown ? press.todoId : null;
}

export function todoShown(state: unknown): void {
  const press = pressOf(state);
  if (press) press.shown = true;
}

export function inboxTabOf(entryKey: string, state?: unknown): InboxFilter {
  return tabs.get(entryKey) ?? (pressOf(state) ? 'todo' : 'unread');
}

export function keepInboxTab(entryKey: string, tab: InboxFilter): void {
  tabs.set(entryKey, tab);
}
