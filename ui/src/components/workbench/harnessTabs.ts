import type { TranslationKey } from '@/i18n/types';
// Which Harness view is on screen, and what an empty Runs/Harness tab says.
// `/harness` now opens 定时和等待 (`WaitsPage`) for bare `/harness`, `?tab=tasks`,
// `?tab=watches`, retired `?tab=` values, `?owner=`, `?session=`, `?task=`,
// `?watch=`, and `?definition=`. Only `?tab=runs` (and `?run=` without a wait
// selection) opens today's Runs ledger (`HarnessPage`).

export type TabKey = 'tasks' | 'watches' | 'runs';

export const TAB_ORDER: TabKey[] = ['tasks', 'watches', 'runs'];
export const DEFAULT_TAB: TabKey = 'tasks';

// Which tab a ``?tab=`` param opens inside HarnessPage. Anything that is not a
// tab opens the default rather than selecting nothing — ``?tab=webhooks`` still
// arrives from links and bookmarks made before the Webhooks tab was removed.
export function harnessTabFromParam(param: string | null | undefined): TabKey {
  return (TAB_ORDER as string[]).includes(param ?? '') ? (param as TabKey) : DEFAULT_TAB;
}

/**
 * True when `/harness?...` targets today's Runs ledger (`HarnessPage`) rather
 * than 定时和等待 (`WaitsPage`). Bare `/harness`, `?tab=tasks`, `?tab=watches`,
 * `?owner=`, `?session=`, `?task=`, `?watch=`, and `?definition=` all return
 * `false` so they open `WaitsPage`.
 */
export function isHarnessRunsRoute(params: URLSearchParams): boolean {
  const tab = params.get('tab');
  if (tab === 'runs') return true;
  if (tab !== null && tab !== '') return false;
  if (params.get('task') || params.get('watch') || params.get('definition')) return false;
  return Boolean(params.get('run'));
}

export function harnessEmptyStateKey(kind: TabKey, hasStoredRows: boolean): TranslationKey {
  if (!hasStoredRows) {
    return kind === 'tasks' ? 'harness.emptyTasks' : kind === 'watches' ? 'harness.emptyWatches' : 'harness.emptyRuns';
  }
  return kind === 'tasks' ? 'harness.noTaskMatches' : kind === 'watches' ? 'harness.noWatchMatches' : 'harness.noRunMatches';
}
