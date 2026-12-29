// Pure Markdown reading for Avibe-to-Avibe letters (no React, no browser APIs):
// text in -> either a repaired mdast tree (`mode: 'markdown'`) or safe plain text (`mode: 'plain'`).
//
// Enforces two invariants before any letter is drawn:
// 1. Bounds: reuses the shared `exceededMarkdownBound` from `markdownBounds.ts` (no second copy)
//    plus parser-throw fallback to bare text.
// 2. Nothing may vanish or reverse direction: converts dropped HTML comments/tags, unused link
//    definitions, footnotes (used and unused), table cells beyond the header row, fenced code info
//    strings, link titles, and empty links into visible content, and strips bidi/zero-width signs
//    AFTER parsing (so entities such as `&#8238;` are caught too) across text and link/image URLs.
import { unified } from 'unified';
import remarkParse from 'remark-parse';
import remarkGfm from 'remark-gfm';
import remarkBreaks from 'remark-breaks';
import remarkCjkFriendly from 'remark-cjk-friendly/parseOnly';

import { exceededMarkdownBound, MARKDOWN_BOUNDS, type MarkdownBoundReason } from './markdownBounds';

export type LetterBoundReason = MarkdownBoundReason | 'parse';

class ExpandedContentBoundError extends Error {
  readonly reason: 'table-cells' | 'chars';

  constructor(reason: 'table-cells' | 'chars') {
    super(reason);
    this.reason = reason;
  }
}

// Bidi overrides/isolates/marks and zero-width characters that can visually disguise text or URLs.
// Preserves ZWNJ (\u200C, Persian) and ZWJ (\u200D, joined emoji like 👩‍💻).
export const INVISIBLE_SIGN_RE = /[\u061C\u180E\u200B\u200E\u200F\u202A-\u202E\u2060\u2066-\u2069\uFEFF]/g;

export function stripInvisibleSigns(value: string): string {
  return value.replace(INVISIBLE_SIGN_RE, '');
}

export type LetterMdastNode = {
  type: string;
  value?: string;
  url?: string;
  title?: string | null;
  alt?: string | null;
  lang?: string | null;
  meta?: string | null;
  ordered?: boolean | null;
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

function isAllowedHttpImageUrl(raw: string): boolean {
  const trimmed = raw.trim();
  if (!trimmed) return false;
  const lower = trimmed.toLowerCase();
  if (!lower.startsWith('http://') && !lower.startsWith('https://')) return false;
  try {
    const parsed = new URL(trimmed);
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
          const id = cur.identifier.toLowerCase();
          // CommonMark resolves references against the FIRST definition for an identifier;
          // later definitions with the same identifier are shadowed and revealed in pass 2.
          if (!defMap.has(id)) {
            defMap.set(id, {
              url: stripInvisibleSigns(typeof cur.url === 'string' ? cur.url : ''),
              title: typeof cur.title === 'string' ? stripInvisibleSigns(cur.title) : null,
            });
          }
        }
      }
      if (cur.children) {
        for (let i = cur.children.length - 1; i >= 0; i -= 1) collectStack.push(cur.children[i]);
      }
    }

    let expandedTableCells = 0;
    let expandedChars = source.length;
    const keptUsedDefs = new Set<string>();

    const addExpandedChars = (count: number): void => {
      if (count <= 0) return;
      expandedChars += count;
      if (expandedChars > MARKDOWN_BOUNDS.maxChars) {
        throw new ExpandedContentBoundError('chars');
      }
    };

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

        // 2. Link definitions: unused AND shadowed duplicate definitions must not vanish;
        //    the first used definition keeps its sanitized URL and clears hidden HTML titles
        //    (revealed on the referencing node).
        if (node.type === 'definition') {
          const id = (node.identifier ?? '').toLowerCase();
          if (!usedDefs.has(id) || keptUsedDefs.has(id)) {
            const raw = sliceSource(node, source)
              ?? `[${node.label ?? node.identifier ?? ''}]: ${node.url ?? ''}${node.title ? ` "${node.title}"` : ''}`;
            const clean = stripInvisibleSigns(raw);
            if (clean) {
              out.push({ type: 'paragraph', children: [{ type: 'text', value: clean }] });
            }
          } else {
            keptUsedDefs.add(id);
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

        // 5. Tables: pad `align` and rows to the widest row so cells beyond the header row never vanish,
        //    checking the expanded rows × maxCols cell budget first so a narrow header with one wide row
        //    cannot multiply into millions of padded cells.
        if (node.type === 'table') {
          const rows = node.children ?? [];
          let maxCols = node.align?.length ?? 0;
          for (const row of rows) {
            const len = row.children?.length ?? 0;
            if (len > maxCols) maxCols = len;
          }
          expandedTableCells += rows.length * Math.max(maxCols, 1);
          if (expandedTableCells > MARKDOWN_BOUNDS.maxTableCells) {
            throw new ExpandedContentBoundError('table-cells');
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

        // 5b. Ordered lists: preserve each item's written number (`value`) and record digit width
        //     so multi-digit markers (e.g. 1986.) get left gutter room on cards.
        if (node.type === 'list' && node.ordered === true) {
          let maxDigits = 1;
          for (const item of node.children ?? []) {
            const marker = /^\s*(\d{1,9})[.)](?=[ \t\r\n]|$)/.exec(sliceSource(item, source) ?? '');
            if (marker) {
              const num = Number(marker[1]);
              const itemData = (item.data ??= {});
              const itemProps = (itemData.hProperties ??= {});
              itemProps.value = num;
              const digits = String(num).length;
              if (digits > maxDigits) maxDigits = digits;
            }
          }
          if (maxDigits > 1) {
            const listData = (node.data ??= {});
            const listProps = (listData.hProperties ??= {});
            listProps['data-ol-digits'] = String(maxDigits);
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

        // 8. Links & link references: strip invisible signs in URL & title, expose empty links,
        //    titles, and disallowed addresses (e.g. local paths or javascript:) as literal text so
        //    nothing vanishes from the Send card or thread.
        if (node.type === 'link' || node.type === 'linkReference') {
          const def = node.type === 'linkReference' && typeof node.identifier === 'string'
            ? defMap.get(node.identifier.toLowerCase())
            : undefined;
          const cleanUrl = stripInvisibleSigns(node.type === 'link' ? (node.url ?? '') : (def?.url ?? ''));
          const cleanTitle = stripInvisibleSigns(
            node.type === 'link' ? (node.title ?? '') : (def?.title ?? ''),
          ).trim();
          if (node.type === 'linkReference' && def) {
            addExpandedChars(cleanUrl.length + cleanTitle.length);
          } else if (cleanTitle) {
            addExpandedChars(cleanTitle.length + 3);
          }
          if (node.type === 'link') {
            node.url = cleanUrl;
            node.title = null;
          }
          transformChildren(node);

          if (!isAllowedAbsoluteLinkUrl(cleanUrl)) {
            if (hasVisibleLinkContent(node)) {
              for (const child of node.children ?? []) out.push(child);
              if (cleanUrl) out.push({ type: 'text', value: ` (${cleanUrl})` });
            } else {
              const raw = stripInvisibleSigns(sliceSource(node, source) ?? `[](${cleanUrl})`);
              out.push({ type: 'text', value: raw });
            }
          } else if (!hasVisibleLinkContent(node)) {
            node.children = [{ type: 'text', value: cleanUrl }];
            out.push(node);
          } else {
            out.push(node);
          }

          if (cleanTitle) {
            out.push({ type: 'text', value: ` "${cleanTitle}"` });
          }
          continue;
        }

        // 9. Images & image references: sanitize URL, alt, and title (title carried via hProperties).
        //    Non-http(s) image addresses (including local paths, data:, mailto:) render as literal text
        //    with the address in brackets so nothing vanishes.
        if (node.type === 'image' || node.type === 'imageReference') {
          const def = node.type === 'imageReference' && typeof node.identifier === 'string'
            ? defMap.get(node.identifier.toLowerCase())
            : undefined;
          const cleanUrl = stripInvisibleSigns(node.type === 'image' ? (node.url ?? '') : (def?.url ?? ''));
          const cleanAlt = stripInvisibleSigns(node.alt ?? '');
          const cleanTitle = stripInvisibleSigns(
            node.type === 'image' ? (node.title ?? '') : (def?.title ?? ''),
          ).trim();
          if (node.type === 'imageReference' && def) {
            addExpandedChars(cleanUrl.length + cleanTitle.length);
          }
          if (!isAllowedHttpImageUrl(cleanUrl)) {
            const parts: string[] = [];
            if (cleanAlt && cleanUrl) parts.push(`${cleanAlt} (${cleanUrl})`);
            else if (cleanUrl) parts.push(cleanUrl);
            else if (cleanAlt) parts.push(cleanAlt);
            if (cleanTitle) parts.push(`"${cleanTitle}"`);
            const literal = parts.join(' ').trim();
            if (literal) out.push({ type: 'text', value: literal });
            continue;
          }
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
  const boundReason = exceededMarkdownBound(rawText);
  if (boundReason) {
    return { mode: 'plain', reason: boundReason, text: stripInvisibleSigns(rawText) };
  }
  try {
    const parsed = letterParser.parse(rawText) as unknown as LetterMdastNode;
    const transformed = letterParser.runSync(parsed as never, { value: rawText } as never) as unknown as LetterMdastNode;
    return { mode: 'markdown', tree: transformed };
  } catch (err) {
    return {
      mode: 'plain',
      reason: err instanceof ExpandedContentBoundError ? err.reason : 'parse',
      text: stripInvisibleSigns(rawText),
    };
  }
}
