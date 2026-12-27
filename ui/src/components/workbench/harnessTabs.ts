import type { TranslationKey } from '@/i18n/types';
// Which Harness view is on screen, and what an empty Runs/Harness tab says.
// Which addresses reach this page at all: src/lib/harnessRoutes.ts.

export type TabKey = 'tasks' | 'watches' | 'runs';

export const TAB_ORDER: TabKey[] = ['tasks', 'watches', 'runs'];
export const DEFAULT_TAB: TabKey = 'tasks';

// Which tab a ``?tab=`` param opens inside HarnessPage. Anything that is not a
// tab opens the default rather than selecting nothing — ``?tab=webhooks`` still
// arrives from links and bookmarks made before the Webhooks tab was removed.
export function harnessTabFromParam(param: string | null | undefined): TabKey {
  return (TAB_ORDER as string[]).includes(param ?? '') ? (param as TabKey) : DEFAULT_TAB;
}

export function harnessEmptyStateKey(kind: TabKey, hasStoredRows: boolean): TranslationKey {
  if (!hasStoredRows) {
    return kind === 'tasks' ? 'harness.emptyTasks' : kind === 'watches' ? 'harness.emptyWatches' : 'harness.emptyRuns';
  }
  return kind === 'tasks' ? 'harness.noTaskMatches' : kind === 'watches' ? 'harness.noWatchMatches' : 'harness.noRunMatches';
}
