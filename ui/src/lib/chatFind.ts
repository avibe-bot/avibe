// Per-session Find logic (avibe-bot/avibe#4238):
// - Rendered-Markdown visible-text matching & occurrence indexing shared with
//   the backend contract (`GET /api/sessions/<id>/messages/find?q=`).
// - HAST rehype plugin (`rehypeFindHighlights`) and rendered-block counter sharing
//   the exact same AST walk so counted matches and rendered `<mark>` elements agree.
import { unified } from 'unified';
import remarkParse from 'remark-parse';
import remarkGfm from 'remark-gfm';
import remarkBreaks from 'remark-breaks';
import remarkCjkFriendly from 'remark-cjk-friendly/parseOnly';
import remarkRehype from 'remark-rehype';

import type { WorkbenchMessage } from '@/context/ApiContext';

import { isBrokeOffNotice, stripBrokeOffLeadingCross } from './brokeOffNotice';
import { isContextReturnedNotice, isConversationResetNotice, isTopicLifecycleNotice } from './chatMessageTypes';
import { chatRowKind, isAgentAuthored } from './chatRowKind';
import { isUnshownInput } from './chatTrigger';
import {
  bindCitations,
  findCitation,
  remapCitations,
  remarkCitationSpans,
  type CitationBinding,
  type EditedText,
  type TextEdit,
} from './citations';
import { readHealthRequest } from './healthRequests';
import { shouldShowPlainMarkdown } from './markdownBounds';
import { isProxyMediaUrl } from './mediaProxy';
import { linkifyMentions, type MentionReference } from './mentions';
import { resultFooterParts } from './resultFooter';

export const CHAT_FIND_PASSIVE_MARK_CLASS = 'rounded-xs bg-gold/25 px-0.5 text-foreground';
export const CHAT_FIND_ACTIVE_MARK_CLASS =
  'rounded-xs bg-gold px-0.5 font-medium text-gold-foreground ring-2 ring-gold/35';

export interface FindMessageMatch {
  message_id: string;
  count: number;
}

export interface ActiveFindMatch {
  messageId: string;
  /** Zero-based occurrence index inside this message. */
  occurrenceInMessage: number;
  /** One-based display index across the whole conversation (`3` in `3 / 12`). */
  globalIndex: number;
}

export interface FindTextSegment {
  text: string;
  kind: 'plain' | 'match' | 'active';
  occ?: number;
}

export interface FindHighlightRange {
  start: number;
  end: number;
  active: boolean;
  occ?: number;
}

const SECRET_LINK_SCHEME = 'avibe-secret';
const SECRET_REQUEST_RE = /\$<([A-Za-z_][A-Za-z0-9_]*)>/g;
const CODE_SPAN_RE = /```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`/g;
const INDENTED_CODE_LINE_RE = /^(?: {4}|\t)/;

/**
 * Rewrite `$<NAME>` markers outside code into `avibe-secret:NAME` links, reporting
 * coordinate edits for citation remapping. Shared by `Markdown.tsx` and Find counting.
 */
export function linkifySecretRequests(text: string): EditedText {
  const edits: TextEdit[] = [];
  if (!text.includes('$<')) return { text, edits };
  const rewrite = (segment: string, base: number) => {
    let at = base;
    return segment
      .split('\n')
      .map((line) => {
        const lineAt = at;
        at += line.length + 1;
        if (INDENTED_CODE_LINE_RE.test(line)) return line;
        return line.replace(SECRET_REQUEST_RE, (marker: string, name: string, offset: number) => {
          const card = `[${name}](${SECRET_LINK_SCHEME}:${name})`;
          edits.push({ start: lineAt + offset, end: lineAt + offset + marker.length, inserted: card.length });
          return card;
        });
      })
      .join('\n');
  };
  let result = '';
  let last = 0;
  CODE_SPAN_RE.lastIndex = 0;
  for (let m = CODE_SPAN_RE.exec(text); m; m = CODE_SPAN_RE.exec(text)) {
    result += rewrite(text.slice(last, m.index), last) + m[0];
    last = m.index + m[0].length;
  }
  return { text: result + rewrite(text.slice(last), last), edits };
}

/**
 * Find non-overlapping case-insensitive ranges in `haystack`, using whole-string
 * `toLowerCase()` (preserving contextual rules such as Greek final sigma `ΟΣ` → `ος`)
 * while mapping offsets back to exact UTF-16 slices in `haystack` even when casing
 * changes UTF-16 length (e.g. `İ` → `i̇`).
 */
function findCaseInsensitiveRanges(
  haystack: string,
  query: string,
): Array<{ start: number; end: number }> {
  if (!haystack || !query.trim()) return [];
  const lowerQuery = query.toLowerCase();
  const lowered = haystack.toLowerCase();
  let idx = lowered.indexOf(lowerQuery);
  if (idx === -1) return [];

  const ranges: Array<{ start: number; end: number }> = [];
  if (lowered.length === haystack.length) {
    // No UTF-16 length-changing case fold occurred (`toLowerCase()` never
    // shrinks UTF-16 length), so indices in `lowered` map 1:1 to `haystack`.
    const step = lowerQuery.length;
    while (idx !== -1) {
      const end = idx + step;
      ranges.push({ start: idx, end });
      idx = lowered.indexOf(lowerQuery, end);
    }
    return ranges;
  }

  const origStart: number[] = [];
  const origEnd: number[] = [];

  for (let i = 0; i < haystack.length; ) {
    const cp = haystack.codePointAt(i)!;
    const charLen = cp > 0xffff ? 2 : 1;
    const lcLen = haystack.slice(i, i + charLen).toLowerCase().length;
    for (let j = 0; j < lcLen; j += 1) {
      origStart.push(i);
      origEnd.push(i + charLen);
    }
    i += charLen;
  }

  while (idx !== -1) {
    const endIdx = idx + lowerQuery.length - 1;
    const start = origStart[idx] ?? Math.min(idx, haystack.length);
    const end = origEnd[endIdx] ?? Math.min(endIdx + 1, haystack.length);
    ranges.push({ start, end });
    idx = lowered.indexOf(lowerQuery, idx + lowerQuery.length);
  }
  return ranges;
}

function countSubstringMatches(haystack: string, lowerQuery: string): number {
  if (!haystack || !lowerQuery) return 0;
  const lowered = haystack.toLowerCase();
  let idx = lowered.indexOf(lowerQuery);
  if (idx === -1) return 0;
  let count = 0;
  const step = lowerQuery.length;
  while (idx !== -1) {
    count += 1;
    idx = lowered.indexOf(lowerQuery, idx + step);
  }
  return count;
}

/** Split plain text (such as a notify pill body) into highlighted segments. */
export function splitTextForFind(
  text: string,
  query: string,
  activeOccurrence: number | null,
): FindTextSegment[] {
  if (!text || !query.trim()) return text ? [{ text, kind: 'plain' }] : [];
  const ranges = findCaseInsensitiveRanges(text, query);
  if (ranges.length === 0) return [{ text, kind: 'plain' }];

  const segments: FindTextSegment[] = [];
  let from = 0;
  for (let i = 0; i < ranges.length; i += 1) {
    const range = ranges[i];
    if (range.start > from) segments.push({ text: text.slice(from, range.start), kind: 'plain' });
    const isActive = activeOccurrence !== null && i === activeOccurrence;
    segments.push({
      text: text.slice(range.start, range.end),
      kind: isActive ? 'active' : 'match',
    });
    from = range.end;
  }
  if (from < text.length) segments.push({ text: text.slice(from), kind: 'plain' });
  return segments;
}

/** Split a label string using precomputed local highlight ranges (used for non-proxy MarkdownImage labels). */
export function splitTextByFindRanges(
  text: string,
  ranges: readonly FindHighlightRange[],
): FindTextSegment[] {
  if (!text || ranges.length === 0) return text ? [{ text, kind: 'plain' }] : [];
  const segments: FindTextSegment[] = [];
  let pos = 0;
  for (const range of ranges) {
    const start = Math.max(0, Math.min(text.length, range.start));
    const end = Math.max(start, Math.min(text.length, range.end));
    if (start > pos) segments.push({ text: text.slice(pos, start), kind: 'plain' });
    if (end > start) {
      segments.push({
        text: text.slice(start, end),
        kind: range.active ? 'active' : 'match',
        ...(range.occ !== undefined ? { occ: range.occ } : {}),
      });
    }
    pos = end;
  }
  if (pos < text.length) segments.push({ text: text.slice(pos), kind: 'plain' });
  return segments;
}

export function parseFindRangesAttr(raw: unknown): FindHighlightRange[] {
  if (typeof raw !== 'string' || !raw) return [];
  try {
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(
      (item): item is FindHighlightRange =>
        Boolean(item) &&
        typeof item === 'object' &&
        typeof (item as FindHighlightRange).start === 'number' &&
        typeof (item as FindHighlightRange).end === 'number' &&
        typeof (item as FindHighlightRange).active === 'boolean' &&
        ((item as FindHighlightRange).occ === undefined || typeof (item as FindHighlightRange).occ === 'number'),
    );
  } catch {
    return [];
  }
}

// ── Shared HAST block walker (used by BOTH rehypeFindHighlights and local counting) ──

type HastNode = {
  type: string;
  tagName?: string;
  value?: string;
  properties?: Record<string, unknown>;
  children?: HastNode[];
};

const SKIPPED_TAGS = new Set(['script', 'style', 'mark', 'svg']);
const BLOCK_TAGS = new Set([
  'p',
  'li',
  'td',
  'th',
  'h1',
  'h2',
  'h3',
  'h4',
  'h5',
  'h6',
  'pre',
  'blockquote',
  'dt',
  'dd',
]);

function hastPlainText(node: HastNode): string {
  if (node.type === 'text' && typeof node.value === 'string') return node.value;
  if (!Array.isArray(node.children)) return '';
  return node.children.map(hastPlainText).join('');
}

function isSkippedAnchor(node: HastNode, citationBinding: CitationBinding | null): boolean {
  if (node.tagName !== 'a') return false;
  const href = typeof node.properties?.href === 'string' ? node.properties.href : '';
  if (href.startsWith('avibe-mention:') || href.startsWith('avibe-secret:')) return true;
  if (citationBinding && findCitation(citationBinding, node, href, hastPlainText(node))) return true;
  return false;
}

type BlockSlot =
  | { kind: 'text'; parent: HastNode; node: HastNode; text: string; start: number; end: number }
  | { kind: 'img'; parent: HastNode; node: HastNode; text: string; start: number; end: number }
  | { kind: 'break'; text: string; start: number; end: number };

function collectBlockSlots(
  node: HastNode,
  slots: BlockSlot[],
  cursor: { offset: number },
  citationBinding: CitationBinding | null,
): void {
  if (!Array.isArray(node.children)) return;
  for (const child of node.children) {
    if (
      (child.type === 'text' || child.type === 'raw') &&
      typeof child.value === 'string' &&
      child.value.length > 0
    ) {
      const start = cursor.offset;
      const end = start + child.value.length;
      slots.push({ kind: 'text', parent: node, node: child, text: child.value, start, end });
      cursor.offset = end;
    } else if (child.type === 'element') {
      const tag = child.tagName ?? '';
      if (SKIPPED_TAGS.has(tag) || isSkippedAnchor(child, citationBinding)) continue;
      if (BLOCK_TAGS.has(tag)) continue;
      if (tag === 'br') {
        // Treat <br> as a newline boundary so lines never concatenate into false cross-line hits.
        const start = cursor.offset;
        const end = start + 1;
        slots.push({ kind: 'break', text: '\n', start, end });
        cursor.offset = end;
        continue;
      }
      if (tag === 'img') {
        const src = typeof child.properties?.src === 'string' ? child.properties.src : '';
        if (src && !isProxyMediaUrl(src)) {
          const alt = typeof child.properties?.alt === 'string' ? child.properties.alt : '';
          const label = `🖼 ${alt || src}`;
          const start = cursor.offset;
          const end = start + label.length;
          slots.push({ kind: 'img', parent: node, node: child, text: label, start, end });
          cursor.offset = end;
        }
        continue;
      }
      collectBlockSlots(child, slots, cursor, citationBinding);
    }
  }
}

function visitHastBlocks(
  tree: HastNode,
  citationBinding: CitationBinding | null,
  onBlock: (block: HastNode, slots: BlockSlot[], combinedText: string) => void,
): void {
  const visit = (node: HastNode) => {
    if (node.type === 'element') {
      const tag = node.tagName ?? '';
      if (SKIPPED_TAGS.has(tag) || isSkippedAnchor(node, citationBinding)) return;
      if (BLOCK_TAGS.has(tag)) {
        const slots: BlockSlot[] = [];
        collectBlockSlots(node, slots, { offset: 0 }, citationBinding);
        if (slots.length > 0) {
          onBlock(node, slots, slots.map((s) => s.text).join(''));
        }
      }
    }
    if (!Array.isArray(node.children)) return;
    // Direct `raw` HTML blocks under `root` render as literal escaped text in ReactMarkdown
    // (called without skipHtml); walk them as standalone leaf blocks so counts and highlights match.
    for (const child of [...node.children]) {
      if (child.type === 'element') {
        visit(child);
      } else if (
        node.type === 'root' &&
        child.type === 'raw' &&
        typeof child.value === 'string' &&
        child.value.length > 0
      ) {
        onBlock(
          node,
          [{ kind: 'text', parent: node, node: child, text: child.value, start: 0, end: child.value.length }],
          child.value,
        );
      }
    }
  };
  visit(tree);
}

/**
 * Rehype plugin that wraps case-insensitive occurrences of `query` in `<mark>` elements
 * inside rendered Markdown text, supporting matches across inline formatting while
 * skipping mention chips, secret-request cards, citation badges, and hidden URLs.
 */
export function rehypeFindHighlights(
  query: string,
  activeOccurrence: number | null,
  citationBinding: CitationBinding | null = null,
) {
  const trimmed = query.trim();
  return () => (tree: HastNode) => {
    if (!trimmed) return;
    let occurrenceCount = 0;

    visitHastBlocks(tree, citationBinding, (_block, slots, combinedText) => {
      const rawRanges = findCaseInsensitiveRanges(combinedText, query);
      if (rawRanges.length === 0) return;

      const ranges: FindHighlightRange[] = rawRanges.map((r) => {
        const occ = occurrenceCount;
        const active = activeOccurrence !== null && occ === activeOccurrence;
        occurrenceCount += 1;
        return { start: r.start, end: r.end, active, occ };
      });

      for (const slot of slots) {
        if (slot.kind === 'break') continue;
        const overlapping = ranges.filter((r) => r.end > slot.start && r.start < slot.end);
        if (overlapping.length === 0) continue;

        if (slot.kind === 'img') {
          const localRanges: FindHighlightRange[] = overlapping
            .map((r) => ({
              start: Math.max(0, r.start - slot.start),
              end: Math.min(slot.text.length, r.end - slot.start),
              active: r.active,
              occ: r.occ,
            }))
            .filter((r) => r.end > r.start);
          if (localRanges.length > 0) {
            slot.node.properties = {
              ...(slot.node.properties ?? {}),
              dataFindRanges: JSON.stringify(localRanges),
            };
          }
          continue;
        }

        if (!Array.isArray(slot.parent.children)) continue;
        const raw = slot.text;
        const replacement: HastNode[] = [];
        let pos = 0;
        for (const range of overlapping) {
          const localStart = Math.max(0, range.start - slot.start);
          const localEnd = Math.min(raw.length, range.end - slot.start);
          if (localStart > pos) {
            replacement.push({ type: 'text', value: raw.slice(pos, localStart) });
          }
          if (localEnd > localStart) {
            replacement.push({
              type: 'element',
              tagName: 'mark',
              properties: {
                'data-chat-find-mark': range.active ? 'active' : 'match',
                ...(range.occ !== undefined ? { 'data-chat-find-occ': String(range.occ) } : {}),
                className: [range.active ? CHAT_FIND_ACTIVE_MARK_CLASS : CHAT_FIND_PASSIVE_MARK_CLASS],
              },
              children: [{ type: 'text', value: raw.slice(localStart, localEnd) }],
            });
          }
          pos = localEnd;
        }
        if (pos < raw.length) {
          replacement.push({ type: 'text', value: raw.slice(pos) });
        }
        const childIndex = slot.parent.children.indexOf(slot.node);
        if (childIndex >= 0) {
          slot.parent.children.splice(childIndex, 1, ...replacement);
        }
      }
    });
  };
}

// ── Rendered-Markdown block extraction & caching for local Find counting ─────

const processorCache = new Map<string, ReturnType<typeof createMarkdownProcessor>>();

function createMarkdownProcessor(softBreaks: boolean, annotateCitations: boolean) {
  const proc = unified()
    .use(remarkParse)
    .use(remarkGfm, { singleTilde: false })
    .use(remarkCjkFriendly);
  if (softBreaks) proc.use(remarkBreaks);
  if (annotateCitations) proc.use(remarkCitationSpans);
  // Mirror ReactMarkdown's default (skipHtml: false), which passes allowDangerousHtml to
  // remark-rehype and then renders `raw` HAST nodes safely as literal escaped text.
  return proc.use(remarkRehype, { allowDangerousHtml: true });
}

function getMarkdownProcessor(softBreaks: boolean, annotateCitations: boolean) {
  const key = `${softBreaks ? 1 : 0}:${annotateCitations ? 1 : 0}`;
  let cached = processorCache.get(key);
  if (!cached) {
    cached = createMarkdownProcessor(softBreaks, annotateCitations);
    processorCache.set(key, cached);
  }
  return cached;
}

const renderedBlocksCache = new WeakMap<WorkbenchMessage, { key: string; blocks: string[] }>();

/**
 * Project a transcript message into the exact visible text blocks that `MessageRow` +
 * `Markdown` render (matching `rehypeFindHighlights` 1-to-1).
 */
function visibleTranscriptBlocks(
  message: WorkbenchMessage,
  showHarnessMessages: boolean,
): string[] {
  const row = chatRowKind(message);
  if (row.kind === 'harness' && (!showHarnessMessages || isUnshownInput(message))) return [];
  if (row.kind === 'notify' && (isConversationResetNotice(message) || isContextReturnedNotice(message))) return [];
  if (row.kind === 'notify' && isTopicLifecycleNotice(message)) return [];
  if (row.kind === 'notify' && message.author === 'harness' && readHealthRequest(message.metadata?.mobile_request)) {
    return [];
  }
  const footerParts = resultFooterParts(message);
  const body = footerParts.body;
  if (!body) return [];
  if (row.kind === 'notify') {
    const visible = isBrokeOffNotice(message) ? stripBrokeOffLeadingCross(body) : body;
    return visible ? [visible] : [];
  }

  const cacheKey = `${showHarnessMessages ? 1 : 0}:${message.text}`;
  const cached = renderedBlocksCache.get(message);
  if (cached && cached.key === cacheKey) return cached.blocks;

  if (shouldShowPlainMarkdown(body)) {
    const blocks = [body];
    renderedBlocksCache.set(message, { key: cacheKey, blocks });
    return blocks;
  }

  const isUser = row.kind === 'user';
  const isHarness = row.kind === 'harness';
  const agentAuthored = isAgentAuthored(message);
  const softBreaks = isUser || isHarness || (row.kind === 'annotation' && row.annotation.direction === 'user');
  const references = (message.content as { references?: MentionReference[] } | null)?.references;
  const agentMentions = agentAuthored || isHarness;

  const storedCitations = agentAuthored
    ? (message.content as { citations?: readonly unknown[] } | null)?.citations
    : undefined;
  let binding: CitationBinding | null = agentAuthored
    ? remapCitations(bindCitations(storedCitations, message.text), footerParts.edits)
    : null;

  let text = body;
  if (agentAuthored) {
    const pass = linkifySecretRequests(text);
    text = pass.text;
    binding = remapCitations(binding, pass.edits);
  }
  const useAgentMentions = agentMentions || (!(references && references.length > 0) && text.includes('#<top'));
  if (useAgentMentions || (references && references.length > 0)) {
    const pass = linkifyMentions(
      text,
      references,
      useAgentMentions ? { agentReply: true } : undefined,
    );
    text = pass.text;
    binding = remapCitations(binding, pass.edits);
  }

  const annotateCitations = Boolean(binding?.bound.length);
  const processor = getMarkdownProcessor(softBreaks, annotateCitations);
  const blocks: string[] = [];
  try {
    const mdast = processor.parse(text);
    const hast = processor.runSync(mdast) as unknown as HastNode;
    visitHastBlocks(hast, binding, (_block, _slots, combinedText) => {
      if (combinedText) blocks.push(combinedText);
    });
  } catch {
    blocks.push(body);
  }

  renderedBlocksCache.set(message, { key: cacheKey, blocks });
  return blocks;
}

/**
 * Exact, zero-false-negative prefilter before running a full unified/remark/rehype
 * AST parse in `buildLocalFindMatches`. Markdown parsing only removes syntax
 * delimiters (except HTML entities `&...;`, the `🖼 ` prefix on non-proxy images,
 * and line endings collapsed to spaces inside code spans / soft breaks), so if
 * `lowerQuery` is not even a subsequence of normalized `rawText.toLowerCase()`
 * when none of those exceptions apply, no rendered HAST block can match.
 */
function canRawTextMatchQuery(rawText: string, lowerQuery: string): boolean {
  if (!rawText) return false;
  if (
    rawText.includes('&')
    || rawText.includes('![')
    || rawText.includes('[^')
    || lowerQuery.includes('\u{1f5bc}')
    || lowerQuery.includes('\u03c3')
    || lowerQuery.includes('\u03c2')
    || lowerQuery.includes('\n')
    || lowerQuery.includes('\r')
  ) {
    return true;
  }
  let lowerRaw = rawText.toLowerCase();
  if (lowerRaw.length !== rawText.length) return true;
  // CommonMark collapses line endings to spaces in inline code spans (`a\nb` -> `a b`)
  // and in soft line breaks when remark-breaks is off. Normalize line endings to spaces
  // before subsequence checking whenever the query contains a space.
  if (lowerQuery.includes(' ') && (lowerRaw.includes('\n') || lowerRaw.includes('\r'))) {
    lowerRaw = lowerRaw.replace(/\r\n?|\n/g, ' ');
  }
  if (lowerRaw.includes(lowerQuery)) return true;
  let pos = 0;
  for (let i = 0; i < lowerQuery.length; i += 1) {
    const found = lowerRaw.indexOf(lowerQuery[i], pos);
    if (found === -1) return false;
    pos = found + 1;
  }
  return true;
}

export function buildLocalFindMatches(
  messages: readonly WorkbenchMessage[],
  query: string,
  showHarnessMessages: boolean,
): FindMessageMatch[] {
  if (!query.trim()) return [];
  const lowerQuery = query.toLowerCase();
  const matches: FindMessageMatch[] = [];
  for (const message of messages) {
    const cacheKey = `${showHarnessMessages ? 1 : 0}:${message.text}`;
    const cached = renderedBlocksCache.get(message);
    if (!cached || cached.key !== cacheKey) {
      if (!canRawTextMatchQuery(message.text, lowerQuery)) continue;
    }
    const blocks = visibleTranscriptBlocks(message, showHarnessMessages);
    let count = 0;
    for (const block of blocks) {
      count += countSubstringMatches(block, lowerQuery);
    }
    if (count > 0) matches.push({ message_id: message.id, count });
  }
  return matches;
}

/**
 * Combine server full-history matches with live local matches in chronological order.
 * Loaded messages adopt the live client count (so newly arrived or updated messages stay
 * immediately in sync), while unloaded messages preserve the server's count and order.
 */
export function mergeFindMatches(
  serverMatches: readonly FindMessageMatch[] | null,
  localMatches: readonly FindMessageMatch[],
  loadedMessageIds: ReadonlySet<string>,
): FindMessageMatch[] {
  if (!serverMatches) return [...localMatches];
  const localById = new Map(localMatches.map((entry) => [entry.message_id, entry.count]));
  const seen = new Set<string>();
  const merged: FindMessageMatch[] = [];

  for (const entry of serverMatches) {
    seen.add(entry.message_id);
    if (loadedMessageIds.has(entry.message_id)) {
      const liveCount = localById.get(entry.message_id) ?? 0;
      if (liveCount > 0) merged.push({ message_id: entry.message_id, count: liveCount });
    } else if (entry.count > 0) {
      merged.push(entry);
    }
  }

  for (const entry of localMatches) {
    if (!seen.has(entry.message_id) && entry.count > 0) {
      merged.push(entry);
    }
  }

  return merged;
}

export function totalFindMatches(matches: readonly FindMessageMatch[]): number {
  let total = 0;
  for (const entry of matches) total += entry.count;
  return total;
}

export function resolveMatchAtIndex(
  matches: readonly FindMessageMatch[],
  flatIndex: number,
): ActiveFindMatch | null {
  if (flatIndex < 0) return null;
  let cursor = 0;
  for (const entry of matches) {
    if (flatIndex < cursor + entry.count) {
      return {
        messageId: entry.message_id,
        occurrenceInMessage: flatIndex - cursor,
        globalIndex: flatIndex + 1,
      };
    }
    cursor += entry.count;
  }
  return null;
}

export function findFlatIndexForAnchor(
  matches: readonly FindMessageMatch[],
  anchor: { messageId: string; occurrenceInMessage: number } | null,
): number | null {
  if (!anchor) return null;
  let cursor = 0;
  for (const entry of matches) {
    if (entry.message_id === anchor.messageId) {
      return cursor + Math.min(Math.max(0, anchor.occurrenceInMessage), entry.count - 1);
    }
    cursor += entry.count;
  }
  return null;
}

/**
 * Choose which match starts active for a new query: prefer the most recent match already in
 * the loaded window (instant visual highlight without an unexpected history fetch), falling
 * back to the newest match in the conversation when all matches live in unloaded history.
 */
export function pickInitialFlatIndex(
  matches: readonly FindMessageMatch[],
  loadedMessageIds: ReadonlySet<string>,
): number {
  const total = totalFindMatches(matches);
  if (total === 0) return -1;
  let cursor = 0;
  let lastLoadedFlatIndex = -1;
  for (const entry of matches) {
    if (loadedMessageIds.has(entry.message_id)) {
      lastLoadedFlatIndex = cursor + entry.count - 1;
    }
    cursor += entry.count;
  }
  return lastLoadedFlatIndex >= 0 ? lastLoadedFlatIndex : total - 1;
}

export function stepFindIndex(currentIndex: number, total: number, delta: 1 | -1): number {
  if (total <= 0) return -1;
  if (currentIndex < 0 || currentIndex >= total) return delta > 0 ? 0 : total - 1;
  return (currentIndex + delta + total) % total;
}
