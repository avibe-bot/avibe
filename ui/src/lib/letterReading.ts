// Pure Markdown reading for Avibe-to-Avibe letters (no React, no browser APIs):
// text in -> either a repaired mdast tree (`mode: 'markdown'`) or safe plain text (`mode: 'plain'`).
//
// Enforces two invariants before any letter is drawn:
// 1. Bounds (from the gate deputy's `bounds.mjs` — aligned to swap to the shared `markdownBounds.ts`
//    helper once that PR lands on master): rejects pathological nesting, emphasis runs, huge tables,
//    footnote floods, or parser throws and falls back to bare text.
// 2. Nothing may vanish or reverse direction: converts dropped HTML comments/tags, unused link
//    definitions, footnotes (used and unused), table cells beyond the header row, fenced code info
//    strings, link titles, and empty links into visible content, and strips bidi/zero-width signs
//    AFTER parsing (so entities such as `&#8238;` are caught too) across text and link/image URLs.
import { unified } from 'unified';
import remarkParse from 'remark-parse';
import remarkGfm from 'remark-gfm';
import remarkBreaks from 'remark-breaks';
import remarkCjkFriendly from 'remark-cjk-friendly/parseOnly';

export const LETTER_MAX_LINE_MARKERS = 20;
export const LETTER_MAX_EMPHASIS_RUNS = 2000;
export const LETTER_MAX_AST_DEPTH = 20;
export const LETTER_MAX_TABLE_CELLS = 5000;
export const LETTER_MAX_FOOTNOTE_MARKS = 200;

export type LetterBoundReason = 'markers' | 'runs' | 'deep' | 'cells' | 'marks' | 'parse';

// Bidi overrides/isolates/marks and zero-width characters that can visually disguise text or URLs.
export const INVISIBLE_SIGN_RE = /[\u061C\u180E\u200B-\u200F\u202A-\u202E\u2060\u2066-\u2069\uFEFF]/g;

export function stripInvisibleSigns(value: string): string {
  return value.replace(INVISIBLE_SIGN_RE, '');
}

const EXCESSIVE_LINE_MARKERS_RE = /^(?:[ \t]*(?:>|[*+-](?=[ \t])|\d{1,9}[.)](?=[ \t]))){21}/m;
const EMPHASIS_RUN_RE = /[*_~]+/g;
const TABLE_DELIMITER_LINE_RE = /^[ \t]*\|?[ \t]*:?-{1,}:?[ \t]*(?:\|[ \t]*:?-{1,}:?[ \t]*)+\|?[ \t]*$/;

function exceedsPreParseTableCells(text: string): boolean {
  if (!text.includes('|') || !text.includes('-')) return false;
  const lines = text.split('\n');
  let totalCells = 0;
  for (let i = 1; i < lines.length; i += 1) {
    const line = lines[i];
    if (!line.includes('|') || !line.includes('-') || !TABLE_DELIMITER_LINE_RE.test(line)) continue;
    const trimmed = line.trim().replace(/^\|/, '').replace(/\|$/, '');
    const cols = trimmed.split('|').length;
    if (cols < 2) continue;
    // Count header + consecutive non-blank lines that GFM table may consume as rows.
    let rows = 1;
    let j = i + 1;
    while (j < lines.length && lines[j].trim() !== '') {
      rows += 1;
      j += 1;
    }
    totalCells += cols * rows;
    if (totalCells > LETTER_MAX_TABLE_CELLS) return true;
    i = j;
  }
  return false;
}

/** Pre-parse bound: catches catastrophic nesting/backtracking/wide-table inputs before the parser runs. */
export function checkLetterPreParseBound(text: string): LetterBoundReason | null {
  if (EXCESSIVE_LINE_MARKERS_RE.test(text)) return 'markers';
  const runs = text.match(EMPHASIS_RUN_RE);
  if (runs && runs.length > LETTER_MAX_EMPHASIS_RUNS) return 'runs';
  if (exceedsPreParseTableCells(text)) return 'cells';
  return null;
}
export type LetterMdastNode = {
  type: string;
  value?: string;
  url?: string;
  title?: string | null;
  alt?: string | null;
  lang?: string | null;
  meta?: string | null;
  identifier?: string;
  label?: string;
  align?: Array<'left' | 'right' | 'center' | null>;
  children?: LetterMdastNode[];
  position?: {
    start?: { offset?: number; line?: number; column?: number };
    end?: { offset?: number; line?: number; column?: number };
  };
  data?: { hProperties?: Record<string, unknown> };
};

export type LetterReadResult =
  | { mode: 'plain'; reason: LetterBoundReason; text: string }
  | { mode: 'markdown'; tree: LetterMdastNode };

/** Iterative (non-recursive) post-parse bound check on the raw mdast tree. */
export function checkLetterTreeBound(tree: LetterMdastNode): LetterBoundReason | null {
  let cells = 0;
  let marks = 0;
  const stack: Array<[LetterMdastNode, number]> = [[tree, 0]];
  while (stack.length > 0) {
    const [node, depth] = stack.pop()!;
    if (depth > LETTER_MAX_AST_DEPTH) return 'deep';
    if (node.type === 'table') {
      const rows = node.children ?? [];
      let maxCols = node.align?.length ?? 0;
      for (const row of rows) {
        const len = row.children?.length ?? 0;
        if (len > maxCols) maxCols = len;
      }
      cells += rows.length * Math.max(maxCols, 1);
      if (cells > LETTER_MAX_TABLE_CELLS) return 'cells';
    }
    if (node.type === 'footnoteReference') {
      marks += 1;
      if (marks > LETTER_MAX_FOOTNOTE_MARKS) return 'marks';
    }
    const children = node.children;
    if (children) {
      for (let i = children.length - 1; i >= 0; i -= 1) {
        stack.push([children[i], depth + 1]);
      }
    }
  }
  return null;
}

const BLOCK_CONTAINERS = new Set(['root', 'blockquote', 'listItem', 'footnoteDefinition']);

function sliceSource(node: LetterMdastNode, source: string): string | null {
  const start = node.position?.start?.offset;
  const end = node.position?.end?.offset;
  if (typeof start === 'number' && typeof end === 'number' && start >= 0 && end >= start && end <= source.length) {
    return source.slice(start, end);
  }
  return null;
}

function hasVisibleLinkContent(node: LetterMdastNode): boolean {
  const stack = [...(node.children ?? [])];
  while (stack.length > 0) {
    const cur = stack.pop()!;
    if (cur.type === 'image' || cur.type === 'imageReference') return true;
    if (typeof cur.value === 'string' && stripInvisibleSigns(cur.value).trim().length > 0) return true;
    if (cur.children) {
      for (const child of cur.children) stack.push(child);
    }
  }
  return false;
}

function isAllowedAbsoluteLinkUrl(raw: string): boolean {
  const trimmed = raw.trim();
  if (!trimmed) return false;
  const lower = trimmed.toLowerCase();
  if (!lower.startsWith('http://') && !lower.startsWith('https://') && !lower.startsWith('mailto:')) return false;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol === 'mailto:') {
      const addr = parsed.pathname.trim();
      return addr.length > 0 && !addr.startsWith('//');
    }
    return (parsed.protocol === 'http:' || parsed.protocol === 'https:') && parsed.hostname.length > 0;
  } catch {
    return false;
  }
}

/** Extract the exact fence info line behind opening backticks/tildes when available. */
function extractFenceInfo(node: LetterMdastNode, source: string): string {
  const raw = sliceSource(node, source);
  if (raw) {
    const firstLine = raw.split(/\r?\n/, 1)[0] ?? '';
    const match = /^[ \t]{0,3}(?:`{3,}|~{3,})[ \t]*(.*)$/.exec(firstLine);
    if (match) return stripInvisibleSigns(match[1].trim());
  }
  return stripInvisibleSigns([node.lang, node.meta].filter(Boolean).join(' ').trim());
}

/** Remark plugin shared by `readLetter` and `UntrustedMarkdown`:
 *  ensures nothing the Markdown parser would normally drop can vanish, and strips
 *  direction marks / invisible signs from every parsed text, attribute, and URL. */
export function remarkRevealLetterContent() {
  return (tree: unknown, file?: { value?: unknown }) => {
    const root = tree as LetterMdastNode;
    const source = typeof file?.value === 'string' ? file.value : '';

    // Pass 1: collect referenced definition IDs and definition records.
    const usedDefs = new Set<string>();
    const defMap = new Map<string, { url: string; title: string | null }>();
    const collectStack: LetterMdastNode[] = [root];
    while (collectStack.length > 0) {
      const cur = collectStack.pop()!;
      if (cur.type === 'linkReference' || cur.type === 'imageReference') {
        if (typeof cur.identifier === 'string') usedDefs.add(cur.identifier.toLowerCase());
      } else if (cur.type === 'definition') {
        if (typeof cur.identifier === 'string') {
          defMap.set(cur.identifier.toLowerCase(), {
            url: stripInvisibleSigns(typeof cur.url === 'string' ? cur.url : ''),
            title: typeof cur.title === 'string' ? stripInvisibleSigns(cur.title) : null,
          });
        }
      }
      if (cur.children) {
        for (const child of cur.children) collectStack.push(child);
      }
    }

    // Pass 2: clean definition nodes themselves so `mdast-util-to-hast` gets sanitized URLs/titles
    // when resolving `linkReference` / `imageReference`.
    const transformChildren = (parent: LetterMdastNode): void => {
      const children = parent.children;
      if (!children) return;
      const inBlockParent = BLOCK_CONTAINERS.has(parent.type);
      const out: LetterMdastNode[] = [];

      for (const node of children) {
        // 1. Raw HTML / HTML comments: never drop; render as literal text.
        if (node.type === 'html') {
          const clean = stripInvisibleSigns(node.value ?? '');
          if (clean) {
            out.push(
              inBlockParent
                ? { type: 'paragraph', children: [{ type: 'text', value: clean }] }
                : { type: 'text', value: clean },
            );
          }
          continue;
        }

        // 2. Link definitions: unused definitions must not vanish; used definitions keep
        //    sanitized URLs and clear hidden HTML titles (revealed on the referencing node).
        if (node.type === 'definition') {
          const id = (node.identifier ?? '').toLowerCase();
          if (!usedDefs.has(id)) {
            const raw = sliceSource(node, source)
              ?? `[${node.label ?? node.identifier ?? ''}]: ${node.url ?? ''}${node.title ? ` "${node.title}"` : ''}`;
            const clean = stripInvisibleSigns(raw);
            if (clean) {
              out.push({ type: 'paragraph', children: [{ type: 'text', value: clean }] });
            }
          } else {
            node.url = stripInvisibleSigns(node.url ?? '');
            node.title = null;
            out.push(node);
          }
          continue;
        }

        // 3. Footnote references: render as visible `[^label]` text (no broken `#` links).
        if (node.type === 'footnoteReference') {
          const label = stripInvisibleSigns(String(node.label ?? node.identifier ?? ''));
          out.push({ type: 'text', value: `[^${label}]` });
          continue;
        }

        // 4. Footnote definitions (both used AND unused): render visibly in place with `[^label]: `.
        if (node.type === 'footnoteDefinition') {
          const label = stripInvisibleSigns(String(node.label ?? node.identifier ?? ''));
          transformChildren(node);
          const prefix: LetterMdastNode = { type: 'text', value: `[^${label}]: ` };
          const fnChildren = node.children ?? [];
          if (fnChildren.length > 0 && fnChildren[0].type === 'paragraph') {
            fnChildren[0].children = [prefix, ...(fnChildren[0].children ?? [])];
            out.push(...fnChildren);
          } else if (fnChildren.length > 0) {
            out.push({ type: 'paragraph', children: [prefix] }, ...fnChildren);
          } else {
            const raw = stripInvisibleSigns(sliceSource(node, source) ?? `[^${label}]:`);
            out.push({ type: 'paragraph', children: [{ type: 'text', value: raw }] });
          }
          continue;
        }

        // 5. Tables: pad `align` and rows to the widest row so cells beyond the header row never vanish.
        if (node.type === 'table') {
          const rows = node.children ?? [];
          let maxCols = node.align?.length ?? 0;
          for (const row of rows) {
            const len = row.children?.length ?? 0;
            if (len > maxCols) maxCols = len;
          }
          if (maxCols > (node.align?.length ?? 0)) {
            const nextAlign = [...(node.align ?? [])];
            while (nextAlign.length < maxCols) nextAlign.push(null);
            node.align = nextAlign;
          }
          for (const row of rows) {
            const cells = (row.children ??= []);
            while (cells.length < maxCols) {
              cells.push({ type: 'tableCell', children: [] });
            }
          }
          transformChildren(node);
          out.push(node);
          continue;
        }

        // 6. Fenced/indented code blocks: reveal any info string behind ``` and strip invisible signs.
        if (node.type === 'code') {
          node.value = stripInvisibleSigns(node.value ?? '');
          const info = extractFenceInfo(node, source);
          if (node.lang) node.lang = stripInvisibleSigns(node.lang);
          if (node.meta) node.meta = stripInvisibleSigns(node.meta);
          if (info) {
            const data = (node.data ??= {});
            const props = (data.hProperties ??= {});
            props['data-code-info'] = info;
          }
          out.push(node);
          continue;
        }

        // 7. Inline text & inline code: strip bidi/zero-width marks AFTER entity decoding.
        if (node.type === 'text' || node.type === 'inlineCode') {
          node.value = stripInvisibleSigns(node.value ?? '');
          out.push(node);
          continue;
        }

        // 8. Links & link references: strip invisible signs in URL & title, expose empty links and titles.
        if (node.type === 'link' || node.type === 'linkReference') {
          const def = node.type === 'linkReference' && typeof node.identifier === 'string'
            ? defMap.get(node.identifier.toLowerCase())
            : undefined;
          const cleanUrl = stripInvisibleSigns(node.type === 'link' ? (node.url ?? '') : (def?.url ?? ''));
          const cleanTitle = stripInvisibleSigns(
            node.type === 'link' ? (node.title ?? '') : (def?.title ?? ''),
          ).trim();
          if (node.type === 'link') {
            node.url = cleanUrl;
            node.title = null;
          }
          transformChildren(node);

          if (!hasVisibleLinkContent(node)) {
            if (isAllowedAbsoluteLinkUrl(cleanUrl)) {
              node.children = [{ type: 'text', value: cleanUrl }];
              out.push(node);
            } else {
              const raw = stripInvisibleSigns(sliceSource(node, source) ?? `[](${cleanUrl})`);
              out.push({ type: 'text', value: raw });
            }
          } else {
            out.push(node);
          }

          if (cleanTitle) {
            out.push({ type: 'text', value: ` "${cleanTitle}"` });
          }
          continue;
        }

        // 9. Images & image references: sanitize URL, alt, and title (title carried via hProperties).
        if (node.type === 'image' || node.type === 'imageReference') {
          const def = node.type === 'imageReference' && typeof node.identifier === 'string'
            ? defMap.get(node.identifier.toLowerCase())
            : undefined;
          const cleanUrl = stripInvisibleSigns(node.type === 'image' ? (node.url ?? '') : (def?.url ?? ''));
          const cleanAlt = stripInvisibleSigns(node.alt ?? '');
          const cleanTitle = stripInvisibleSigns(
            node.type === 'image' ? (node.title ?? '') : (def?.title ?? ''),
          ).trim();
          if (node.type === 'image') {
            node.url = cleanUrl;
            node.title = cleanTitle || null;
          }
          node.alt = cleanAlt;
          if (cleanTitle) {
            const data = (node.data ??= {});
            const props = (data.hProperties ??= {});
            props['data-image-title'] = cleanTitle;
          }
          out.push(node);
          continue;
        }

        // Default: recurse into children.
        transformChildren(node);
        out.push(node);
      }

      parent.children = out;
    };

    transformChildren(root);
  };
}

const letterParser = unified()
  .use(remarkParse)
  .use(remarkGfm, { singleTilde: false })
  .use(remarkCjkFriendly)
  .use(remarkBreaks)
  .use(remarkRevealLetterContent);

/** Parse a letter into either a bounded, repaired mdast tree or bare plain text. */
export function readLetter(rawText: string): LetterReadResult {
  const preReason = checkLetterPreParseBound(rawText);
  if (preReason) {
    return { mode: 'plain', reason: preReason, text: stripInvisibleSigns(rawText) };
  }
  try {
    const parsed = letterParser.parse(rawText) as unknown as LetterMdastNode;
    const postReason = checkLetterTreeBound(parsed);
    if (postReason) {
      return { mode: 'plain', reason: postReason, text: stripInvisibleSigns(rawText) };
    }
    const transformed = letterParser.runSync(parsed as never, { value: rawText } as never) as unknown as LetterMdastNode;
    return { mode: 'markdown', tree: transformed };
  } catch {
    return { mode: 'plain', reason: 'parse', text: stripInvisibleSigns(rawText) };
  }
}

/** Flatten all visible text inside a repaired `LetterMdastNode` tree (including code info, image alt/title, link URLs). */
export function collectVisibleLetterText(node: LetterMdastNode): string {
  const parts: string[] = [];
  const stack: LetterMdastNode[] = [node];
  while (stack.length > 0) {
    const cur = stack.pop()!;
    const hProps = cur.data?.hProperties;
    if (typeof hProps?.['data-code-info'] === 'string' && hProps['data-code-info']) {
      parts.push(hProps['data-code-info']);
    }
    if (cur.type === 'image' || cur.type === 'imageReference') {
      if (typeof cur.alt === 'string' && cur.alt) parts.push(cur.alt);
      if (typeof cur.title === 'string' && cur.title) parts.push(cur.title);
      else if (typeof hProps?.['data-image-title'] === 'string' && hProps['data-image-title']) {
        parts.push(hProps['data-image-title']);
      }
    }
    if (typeof cur.value === 'string' && cur.value) {
      parts.push(cur.value);
    }
    const children = cur.children;
    if (children) {
      for (let i = children.length - 1; i >= 0; i -= 1) {
        stack.push(children[i]);
      }
    }
  }
  return parts.join(' ');
}
