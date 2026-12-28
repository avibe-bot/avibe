// 「和歪比聊这封」: the letter becomes the quote of that chat's draft. Everything after that, keeping it, sending it, taking
// it off, is what the draft does with a quoted message (`lib/draftWithQuote`). Nothing is sent from here.
import type { ApiContextType, MessageQuote } from '@/context/ApiContext';
import { sessionDraftQuotes } from '@/lib/sessionDraftQuotes';

import type { ListedLetter } from './lettersListApi';

/** So a quote names a letter (`storage/message_quotes.py`). The instance finds it itself, and never takes it from here. */
export const quoteOfLetter = (id: string, row?: ListedLetter): MessageQuote => ({
  message_id: `letter:${id}`, number: null, author: 'letter', author_name: null, at: row?.at ?? '', state: 'ok', kind: 'letter', selection: null,
  ...(row ? { letter: row } : {}),
});

export async function hangLetter(
  api: Pick<ApiContextType, 'getSessionDraft' | 'getCachedSessionDraft' | 'setSessionDraft'>, sessionId: string, id: string, row?: ListedLetter,
): Promise<void> {
  // What stands in that box stays, also what he typed on another device.
  const text = await api.getSessionDraft(sessionId).then((draft) => draft.text, () => api.getCachedSessionDraft(sessionId) ?? '');
  sessionDraftQuotes.set(sessionId, quoteOfLetter(id, row));
  // Kept on this device at once, so the chat opens with it; the instance answers later.
  void api.setSessionDraft(sessionId, text);
}
