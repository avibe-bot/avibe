import type { TFunction } from 'i18next';

export interface RowSummary {
  text: string;
  kind?: 'image';
}

/** Shared outer surface styling for a 54 px two-line conversation row (TopicRow and InboxRow). */
export const CONVERSATION_ROW_SURFACE_CLASS =
  'press press-surface flex min-h-[3.375rem] min-w-0 flex-1 items-center gap-2.5 rounded-lg px-3 py-2 text-left hover:bg-wash active:bg-wash-press';

/** Format the server-computed row summary for display (never parses raw message markdown). */
export function formatRowSummary(summary: RowSummary | null | undefined, t: TFunction): string | null {
  if (!summary) return null;
  if (summary.kind === 'image') {
    return summary.text
      ? t('topics.summary.imageNamed', { name: summary.text })
      : t('topics.summary.image');
  }
  return summary.text || null;
}

/** Inline Project suffix appended inside the truncating title element of an Inbox row. */
export function formatRowPlace(place: string): string {
  return ` · ${place}`;
}

/** Tab counter capped at 99+ for the Inbox Unread tab. */
export function formatInboxTabCount(count: number): string {
  return count > 99 ? '99+' : String(count);
}
