import { passagesOf, type QuotedPassage } from './passages';
import type { MessageQuote, WorkbenchMessage } from '../context/ApiContext';
import type { ComposerAttachment } from '../components/workbench/Composer';
import type { MentionReference } from './mentions';

/** The server's marker for a typed message whose Turn ended with its delivery unconfirmed. */
export const isUnconfirmedRow = (row: WorkbenchMessage) => row.unconfirmed === true;

/** The person's own steer whose receipt is not known yet: drawn as sending, with nothing to do.
 *  Another source's (a Task's, a Watch's) stays in the queue strip, under its fence and hiding rules. */
export const isSendingRow = (row: WorkbenchMessage) => (
  row.state === 'reconciling_steer' && (row.source ?? row.author) === 'user'
);

/** The person's own message that the server holds and has not handed over yet (the part that runs the
 *  Agents is away, or it met a Turn that was just ending and the next begins with it). It is sent, and
 *  goes on by itself: it stands in the chat, not in the queue. */
export const isWaitingRow = (row: WorkbenchMessage) => (
  (row.state === 'reserved' || row.next_turn === true) && (row.source ?? row.author) === 'user'
);

/** Whether the person can take it back into the input: their own words, not on their way to the Agent yet, and no files,
 *  which the input could not take along. */
export const canTakeBack = (row: WorkbenchMessage) => (
  row.source === 'user' && !['pending_steer', 'steering', 'reconciling_steer'].includes(String(row.state ?? ''))
  && !(Array.isArray(row.content?.attachments) && row.content.attachments.length > 0)
);

const text = (value: unknown) => (typeof value === 'string' ? value : '');

/** What Send again sends: the row's words, files and mentions, as the composer would send them. */
export function resendParts(item: WorkbenchMessage): { text: string; attachments: ComposerAttachment[]; references: MentionReference[]; quote: MessageQuote | null; passages: QuotedPassage[] } {
  const content = item.content ?? {};
  const files = Array.isArray(content.attachments) ? content.attachments : [];
  return {
    text: item.text ?? '',
    attachments: files.flatMap((raw, index): ComposerAttachment[] => {
      if (!raw || typeof raw !== 'object') return [];
      const file = raw as Record<string, unknown>;
      const mime = text(file.mime) || text(file.mimetype);
      const token = text(file.token);
      return [{
        localId: token || `resend-${index}`,
        token,
        name: text(file.name),
        mime,
        size: typeof file.size === 'number' ? file.size : 0,
        kind: file.kind === 'image' || (!file.kind && mime.startsWith('image/')) ? 'image' : 'file',
        url: text(file.url),
        ...(typeof file.width === 'number' ? { width: file.width } : {}),
        ...(typeof file.height === 'number' ? { height: file.height } : {}),
        status: 'ready',
      }];
    }),
    references: Array.isArray(content.references) ? (content.references as MentionReference[]) : [],
    quote: item.quote?.state === 'ok' ? item.quote : null,
    passages: passagesOf(item),
  };
}
