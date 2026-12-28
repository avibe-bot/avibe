import type { TranslationKey } from '@/i18n/types';
// The top tabs of HarnessPage (Tasks and Watches are doors to `/harness`; Runs
// is the ledger drawn here) and the Runs empty-state copy.
// Which addresses reach this page at all: src/lib/harnessRoutes.ts.

export type TabKey = 'tasks' | 'watches' | 'runs';

export const TAB_ORDER: TabKey[] = ['tasks', 'watches', 'runs'];

export function harnessRunsEmptyStateKey(hasStoredRows: boolean): TranslationKey {
  return hasStoredRows ? 'harness.noRunMatches' : 'harness.emptyRuns';
}
