// The Inbox's tab. Whoever comes to the Inbox stands on Unread: from another page, a fresh start, a
// reload (owner, 2026-12-29). While they are there it changes when they tap it and never otherwise:
// not when the last unread conversation is read, not after a while away (owner, 2026-12-27). Going
// back to a visit finds the tab it was left on, so the tab belongs to that visit's history entry and
// lives as long as the page does, never in the browser's storage.
export type InboxFilter = 'unread' | 'all' | 'todo';

const tabs = new Map<string, InboxFilter>();

export function inboxTabOf(entryKey: string): InboxFilter {
  return tabs.get(entryKey) ?? 'unread';
}

export function keepInboxTab(entryKey: string, tab: InboxFilter): void {
  tabs.set(entryKey, tab);
}
