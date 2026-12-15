import type { WorkbenchMessage } from '../context/ApiContext';
import type { ComposerAttachment } from '../components/workbench/Composer';
import type { MentionReference } from './mentions';

/** The server's marker for a typed message whose Turn ended with its delivery unconfirmed. */
export const isUnconfirmedRow = (row: WorkbenchMessage) => row.unconfirmed === true;

/** A steer whose receipt is not known yet: drawn as sending, with nothing to do. */
export const isSendingRow = (row: WorkbenchMessage) => row.state === 'reconciling_steer';

const text = (value: unknown) => (typeof value === 'string' ? value : '');

/** What Send again sends: the row's words, files and mentions, as the composer would send them. */
export function resendParts(item: WorkbenchMessage): { text: string; attachments: ComposerAttachment[]; references: MentionReference[] } {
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
  };
}
