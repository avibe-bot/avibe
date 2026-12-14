// Pure selection, grouping, and label helpers for Settings › Experimental ›
// Information cocoon session selector (docs/plans/vibey-source-filter-session-whitelist.md).
import type { TFunction } from 'i18next';

import { getBackendUiMeta } from '@/lib/agentBackends';
import { resolveSessionDisplayTitle, type Bot } from '@/lib/bots';
import type { SourceFilterSessionEntry } from './sourceFilterApi';

export type SelectionCounts = {
  selectedCount: number;
  eligibleCount: number;
};

export function isEntryEligible(entry: SourceFilterSessionEntry): boolean {
  return entry.selectable && entry.status === 'active' && entry.inactive_reason === null;
}

export function summarizeDraftSelection(
  draft: ReadonlyMap<string, SourceFilterSessionEntry>,
): SelectionCounts {
  let eligibleCount = 0;
  for (const entry of draft.values()) {
    if (isEntryEligible(entry)) eligibleCount += 1;
  }
  return {
    selectedCount: draft.size,
    eligibleCount,
  };
}

export function mergeUniqueSessionEntries(
  existing: readonly SourceFilterSessionEntry[],
  incoming: readonly SourceFilterSessionEntry[],
): SourceFilterSessionEntry[] {
  const seen = new Set(existing.map((entry) => entry.id));
  const merged = [...existing];
  for (const entry of incoming) {
    if (seen.has(entry.id)) continue;
    seen.add(entry.id);
    merged.push(entry);
  }
  return merged;
}

export type PickerSections = {
  searching: boolean;
  /** Shown only when not searching: pinned at top for quick unchecking (including inactive saved items). */
  pinnedSelected: SourceFilterSessionEntry[];
  /** Selectable Vibey rows (either remaining recent rows or search matches). */
  supportedRows: SourceFilterSessionEntry[];
  /** Shown only when searching: matched non-Vibey/disabled rows. */
  unsupportedRows: SourceFilterSessionEntry[];
  noResults: boolean;
};

export function buildPickerSections(
  candidates: readonly SourceFilterSessionEntry[],
  draftSelected: ReadonlyMap<string, SourceFilterSessionEntry>,
  query: string,
): PickerSections {
  const searching = query.trim().length > 0;

  if (!searching) {
    const pinnedSelected = Array.from(draftSelected.values());
    const supportedRows = candidates.filter(
      (entry) => entry.selectable && !draftSelected.has(entry.id),
    );
    return {
      searching: false,
      pinnedSelected,
      supportedRows,
      unsupportedRows: [],
      noResults: false,
    };
  }

  const supportedRows = candidates.filter((entry) => entry.selectable || draftSelected.has(entry.id));
  const unsupportedRows = candidates.filter((entry) => !entry.selectable && !draftSelected.has(entry.id));
  return {
    searching: true,
    pinnedSelected: [],
    supportedRows,
    unsupportedRows,
    noResults: supportedRows.length === 0 && unsupportedRows.length === 0,
  };
}

export type SessionBotTitleLookup = {
  botForSession: (sessionId: string | null | undefined) => Bot | undefined;
  displayName: (bot: Bot) => string;
};

export function sessionDisplayTitle(
  entry: SourceFilterSessionEntry,
  t: TFunction,
  bots?: SessionBotTitleLookup,
): string {
  return resolveSessionDisplayTitle({
    sessionId: entry.id,
    title: entry.title,
    botForSession: bots?.botForSession ?? (() => undefined),
    botDisplayName: bots?.displayName ?? ((bot) => bot.display_name || bot.handle),
    fallback: t('workbench.untitledSession'),
  });
}

export function sessionBackendDisplayName(entry: SourceFilterSessionEntry): string {
  if (entry.backend) return getBackendUiMeta(entry.backend).label;
  return entry.agent_name?.trim() || '—';
}

const PLATFORM_LABELS: Record<string, string> = {
  slack: 'Slack',
  discord: 'Discord',
  telegram: 'Telegram',
  feishu: 'Feishu',
  lark: 'Lark',
  wechat: 'WeChat',
};

export function sessionContextLabel(entry: SourceFilterSessionEntry, t: TFunction): string | null {
  const scopeLabel = entry.scope_label?.trim();
  if (scopeLabel) return scopeLabel;
  if (entry.kind === 'bot') return t('settings.experimental.sourceFilter.scope.botSessionContext');
  if (entry.platform && entry.platform !== 'avibe') {
    return PLATFORM_LABELS[entry.platform.toLowerCase()] ?? entry.platform;
  }
  return null;
}
