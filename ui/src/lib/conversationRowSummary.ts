import type { TFunction } from 'i18next';

/** Who wrote the words of a row: the reader, or somebody else by name. Absent for the Agent, and where nobody
 *  knows who wrote. The server decides it for each reader. */
export type RowSpeaker = { kind: 'you' } | { kind: 'person'; name: string };

/** The last message a person can see in the chat, short. */
export interface RowSummary {
  text: string;
  /** ``image``: a picture, ``text`` its name or empty. ``annotation``: a mark on a Show Page without words. */
  kind?: 'image' | 'annotation';
  speaker?: RowSpeaker;
}

export const sameRowSummary = (a: RowSummary | null | undefined, b: RowSummary | null | undefined): boolean => {
  if (a === b) return true;
  if (!a || !b) return false;
  return a.text === b.text && a.kind === b.kind && a.speaker?.kind === b.speaker?.kind
    && (a.speaker?.kind === 'person' ? a.speaker.name : '') === (b.speaker?.kind === 'person' ? b.speaker.name : '');
};

/** Shared outer surface styling for a 54 px two-line conversation row (TopicRow and InboxRow). */
export const CONVERSATION_ROW_SURFACE_CLASS =
  'press press-surface flex min-h-[3.375rem] min-w-0 flex-1 items-center gap-2.5 rounded-lg px-3 py-2 text-left hover:bg-wash active:bg-wash-press';

/** Format the server-computed row summary for display (never parses raw message markdown). */
export function formatRowSummary(summary: RowSummary | null | undefined, t: TFunction): string | null {
  const words = summary && summaryWords(summary, t);
  if (!words) return null;
  if (summary.speaker?.kind === 'you') return t('topics.summary.you', { words });
  if (summary.speaker?.kind === 'person') return t('topics.summary.person', { name: summary.speaker.name, words });
  return words;
}

function summaryWords(summary: RowSummary, t: TFunction): string {
  if (summary.kind === 'image') {
    return summary.text
      ? t('topics.summary.imageNamed', { name: summary.text })
      : t('topics.summary.image');
  }
  return summary.text || (summary.kind === 'annotation' ? t('topics.summary.annotation') : '');
}

/** Inline Project suffix appended inside the truncating title element of an Inbox row. */
export function formatRowPlace(place: string): string {
  return ` · ${place}`;
}

/** Tab counter capped at 99+ for the Inbox Unread tab. */
export function formatInboxTabCount(count: number): string {
  return count > 99 ? '99+' : String(count);
}
