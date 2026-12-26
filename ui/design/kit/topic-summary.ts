// PROPOSED (ui/design: topics/row-layouts/rule): the short summary under a topic's title on the phone list.
// From the first line of the last answer it keeps the first sentence and nothing more:
//   1. it ends at the first 。！？ . ! ? (the stop itself is dropped unless it is a question or exclamation
//      mark), with no dots after it;
//   2. it is never wider than `cap` Chinese characters (a Latin letter counts as half of one);
//   3. beyond the cap it goes back to the last comma, or else to the last whole word, and ends in …
//      (the … counts within the cap);
//   4. a word, a number with its unit's digits, and an address are never cut; an address is shown short
//      (a site by its name, a file by its last part); markdown marks are left out; a picture is named.
// `many` (the Inbox's row for what he has not read, ui/design: inbox/rows/*): the same rule over a wider
// cap, taking whole sentences while they fit, so that two lines end where a sentence ends.
// Pure: no React, no product imports, so that the server or the page can take it as it is.

export type SummaryLang = 'zh' | 'en';

/** How many Chinese characters wide the summary may be. Found by looking (topics/row-layouts/caps). */
export const SUMMARY_CAP = 16;

const WIDE = /[\u2E80-\u9FFF\uAC00-\uD7AF\uF900-\uFAFF\uFE30-\uFE4F\uFF00-\uFFEF\u{1F000}-\u{1FAFF}]/u;
/** Width in Chinese characters: a wide glyph is 1, anything else a half. */
export const summaryWidth = (text: string) => Array.from(text).reduce((sum, glyph) => sum + (WIDE.test(glyph) ? 1 : 0.5), 0);

// What is never cut: an address, a path, a Latin word or number with what holds it together.
const ATOM = /https?:\/\/[^\s，。！？；、）」』>]+|(?:~|\.\.?)?\/[\w.-]+(?:\/[\w.-]+)+\/?|[A-Za-z0-9]+(?:[._\-/@#:+%'’~][A-Za-z0-9]+)*|\s+|./gu;
const SITE = /^https?:\/\//;
const PATH = /^(?:~|\.\.?)?\/[\w.-]+\//;
const isAddress = (atom: string) => SITE.test(atom) || PATH.test(atom);

/** An address as short as it stays whole: a site by its name, a file by its last part. */
function shortAddress(address: string): string {
  if (SITE.test(address)) {
    const [name, ...rest] = address.replace(SITE, '').replace(/^www\./, '').split('/');
    return rest.join('/').length ? `${name}/…` : name;
  }
  const parts = address.split('/').filter(Boolean);
  return parts.length > 1 ? `…/${parts[parts.length - 1]}` : address;
}

const STOPS = new Set(['。', '！', '？', '!', '?']);
const KEPT = new Set(['！', '？', '!', '?']);
const COMMAS = new Set(['，', '、', '；', '：', ',', ';', ':', '—']);

/** The first line that says something, without markdown; or the picture it is. */
function plainLine(text: string): { line: string; picture: string | null } {
  const first = text.split(/\r?\n/).map((each) => each.trim()).find((each) => /[\p{L}\p{N}]/u.test(each)) ?? '';
  const picture = /^!\[([^\]]*)\]\([^)]*\)$/.exec(first);
  if (picture) return { line: '', picture: picture[1].trim() };
  const line = first
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    .replace(/^(?:#{1,6}\s+|>\s+|[-*+]\s+|\d+[.)]\s+)/, '')
    .replace(/(\*\*|__|~~)(.+?)\1/g, '$2')
    .replace(/\*([^*\s][^*]*?)\*/g, '$1')
    .replace(/`([^`]+)`/g, '$1');
  return { line: line.trim(), picture: null };
}

/** Small English words a cut line does not end on ("… is down from…" reads as a slip). */
const TAILS = new Set(['a', 'an', 'the', 'to', 'of', 'and', 'or', 'from', 'in', 'on', 'at', 'for', 'by', 'with', 'is', 'are', 'was', 'that']);

/** Whole atoms that fit, ended in …, the … counted within the cap: back to the last comma when that keeps
 *  at least half, else to the last whole word. */
function cutBack(kept: string[], comma: number, cap: number): string {
  const toComma = comma >= 0 ? kept.slice(0, comma) : [];
  const words = toComma.length && summaryWidth(toComma.join('')) >= cap / 2 ? toComma : [...kept];
  const tail = () => words[words.length - 1] ?? '';
  while (words.length > 1 && (summaryWidth(words.join('').trimEnd()) > cap - 1 || /^[\s，、；：,;:—]+$/u.test(tail()) || TAILS.has(tail().toLowerCase()))) words.pop();
  return `${words.join('').trimEnd()}…`;
}

export function summarize(text: string, lang: SummaryLang, cap: number = SUMMARY_CAP, many = false): string {
  const { line, picture } = plainLine(text);
  if (picture !== null) {
    const word = lang === 'en' ? 'Image' : '图片';
    const named = picture && summaryWidth(picture) <= cap - 3 ? picture : '';
    return named ? `${word}${lang === 'en' ? ': ' : '：'}${named}` : word;
  }
  const atoms: string[] = line.match(ATOM) ?? [];
  if (atoms.length === 1 && isAddress(atoms[0])) return shortAddress(atoms[0]);
  const kept: string[] = [];
  let width = 0;
  let comma = -1;
  // `many`: how much of `kept` the last whole sentence reaches (its ？ or ！ with it, its full stop not).
  let whole = 0;
  // A Latin full stop ends the sentence at the line's end, or before a space and a new start.
  const latinStop = (at: number) => {
    const next = atoms[at + 1];
    const after = atoms[at + 2];
    return next === undefined || (/^\s+$/.test(next) && (after === undefined || /^[\p{Lu}\p{N}"“「\u2E80-\u9FFF]/u.test(after)));
  };
  for (let at = 0; at < atoms.length; at += 1) {
    const atom = atoms[at];
    const ends = STOPS.has(atom) || (atom === '.' && latinStop(at));
    if (ends && !many) return `${kept.join('').trimEnd()}${KEPT.has(atom) ? atom : ''}`;
    const shown = isAddress(atom) ? shortAddress(atom) : atom;
    const wide = summaryWidth(shown);
    // A full stop is left out where the summary ends, so it never counts against the cap.
    if (ends && !KEPT.has(atom)) whole = kept.length;
    if (width + wide > cap) {
      // Whole sentences, when they fill at least half; else the next one is cut back like any other.
      const sentences = kept.slice(0, whole).join('').trimEnd();
      return summaryWidth(sentences) >= cap / 2 ? sentences : cutBack(kept, comma, cap);
    }
    kept.push(shown);
    width += wide;
    if (ends && KEPT.has(atom)) whole = kept.length;
    if (COMMAS.has(atom)) comma = kept.length - 1;
  }
  // The line ended: its last full stop, or what hangs at its end (a colon before a list), is left out.
  return kept.join('').trim().replace(many ? /[，、；：,;:—。.]+$/u : /[，、；：,;:—]+$/u, '');
}
