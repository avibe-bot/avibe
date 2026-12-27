// Pointing at a message of the chat: what a quote of it says, and which lines of an answer are one.
import type { MessageQuote, QuotedSentence, WorkbenchMessage } from '../context/ApiContext';
import type { EditedText, TextEdit } from './citations';
import { formatMentionsPlainText, type MentionReference } from './mentions';
import { markdownToPlainText } from './messageExcerpt';

const words = (text: string) => text.replace(/\s+/g, ' ').trim();

/** Only what one of the two said in this chat, and only once the instance has it (`storage/message_quotes.py`). What came
 *  from a chat app is none of its own: words picked there go into the box as text. */
export function canBeQuoted(message: WorkbenchMessage | undefined): message is WorkbenchMessage {
  if (!message || message.withdrawn || message.unsent || message.delivery_pending || message.platform !== 'avibe') return false;
  const files = message.content?.attachments;
  return ((message.author === 'user' && message.type === 'user') || (message.author === 'agent' && (message.type === 'result' || message.type === 'output')))
    && Boolean(message.text?.trim() || (Array.isArray(files) && files.length));
}

/** The quote as it will stand on the page, before the instance has answered. */
export function quoteOf(message: WorkbenchMessage, picked: string | null = null): MessageQuote {
  const plain = words(markdownToPlainText(message.text ?? ''));
  const line = words(markdownToPlainText((message.text ?? '').trim().split('\n', 1)[0]));
  const text = picked ? words(picked) : line;
  const [file] = (Array.isArray(message.content?.attachments) ? message.content.attachments : []) as { kind?: string; name?: string }[];
  const shown = formatMentionsPlainText(text, (message.content as { references?: MentionReference[] } | null)?.references);
  return {
    message_id: message.id,
    number: null,
    author: message.author,
    author_name: null,
    at: message.created_at,
    state: 'ok',
    text,
    ...(shown === text ? {} : { shown }),
    ...(picked ? { picked: true, selection: text } : { selection: null, ...(plain !== line ? { more: true } : {}) }),
    ...(!text && file ? (file.kind === 'image' ? { kind: 'image' as const } : { kind: 'file' as const, name: file.name ?? null }) : {}),
  };
}

/**
 * Markdown lets a quote run on into the line below it. Whoever answers right under a quote means its end, so the
 * lines the instance named are closed with an empty one. `at` finds them again by their line in the new text.
 */
export function closeQuotes(text: string, sentences: readonly QuotedSentence[]): EditedText & { at: Map<number, QuotedSentence> } {
  const lines = text.split('\n');
  const edits: TextEdit[] = [];
  const at = new Map<number, QuotedSentence>();
  const out: string[] = [];
  const starts = new Map(sentences.map((each) => [each.line, each]));
  let offset = 0;
  let open: number | null = null;
  lines.forEach((line, index) => {
    const sentence = starts.get(index);
    if (open === index && line.trim()) {
      out.push('');
      edits.push({ start: offset, end: offset, inserted: 1 });
    }
    if (sentence && line.startsWith('>')) {
      at.set(out.length + 1, sentence);
      open = index + sentence.lines;
    }
    out.push(line);
    offset += line.length + 1;
  });
  return { text: out.join('\n'), edits, at };
}
