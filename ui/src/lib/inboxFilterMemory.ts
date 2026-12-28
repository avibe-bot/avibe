// The Inbox tab a person chose. It changes when they tap it and never otherwise: not when the
// last unread conversation is read, not after a while away (owner, 2026-12-27). A first visit
// opens Unread. Mirrors the localStorage conventions used elsewhere in the UI (module-level
// key, best-effort try/catch).
// SCRATCH (the 待办 lab): a third tab.
export type InboxFilter = 'unread' | 'all' | 'todo';

const STORAGE_KEY = 'vibe-remote:inbox-filter';

export function readInboxFilter(): InboxFilter {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    const tab = raw ? (JSON.parse(raw) as { tab?: unknown } | null)?.tab : null;
    if (tab === 'all' || tab === 'todo') return tab;
  } catch {
    // Best-effort persistence only (private mode / SSR / corrupt value).
  }
  return 'unread';
}

export function writeInboxFilter(tab: InboxFilter): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify({ tab }));
  } catch {
    // Best-effort persistence only.
  }
}
