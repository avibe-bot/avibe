// Per-session Find logic (avibe-bot/avibe#4238):
// - Pure visible-text matching & occurrence indexing shared with the server contract
//   (`GET /api/sessions/<id>/messages/find?q=`).
// - HAST rehype plugin (`rehypeFindHighlights`) for React-native inline <mark>
//   highlighting inside Markdown bodies without imperative DOM mutation.
import type { WorkbenchMessage } from '@/context/ApiContext';

import { chatRowKind } from './chatRowKind';
import { readHealthRequest } from './healthRequests';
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
}

const CODE_SPAN_RE = /```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`/g;
const MARKDOWN_IMAGE_RE = /!\[[^\]]*\]\([^)\n]+\)/g;
const MARKDOWN_LINK_RE = /\[([^\]]+)\]\([^)\n]+\)/g;

/** Mirror backend `_strip_hidden_markdown_urls` so local typing counts agree with server counts. */
export function stripHiddenMarkdownUrls(text: string): string {
  if (!text.includes('](')) return text;
  const cleanSegment = (segment: string) =>
    segment.replace(MARKDOWN_IMAGE_RE, '').replace(MARKDOWN_LINK_RE, '$1');

  let out = '';
  let last = 0;
  CODE_SPAN_RE.lastIndex = 0;
  for (let match = CODE_SPAN_RE.exec(text); match; match = CODE_SPAN_RE.exec(text)) {
    out += cleanSegment(text.slice(last, match.index)) + match[0];
    last = match.index + match[0].length;
  }
  return out + cleanSegment(text.slice(last));
}

export function visibleTranscriptText(message: WorkbenchMessage, showHarnessMessages: boolean): string {
  const row = chatRowKind(message);
  if (row.kind === 'harness' && !showHarnessMessages) return '';
  if (row.kind === 'notify' && message.author === 'harness' && readHealthRequest(message.metadata?.mobile_request)) {
    return '';
  }
  const { body } = resultFooterParts(message);
  if (!body) return '';
  if (row.kind === 'notify') return body;
  return stripHiddenMarkdownUrls(body);
}

export function countSubstringMatches(haystack: string, query: string): number {
  if (!haystack || !query.trim()) return 0;
  const lowerHaystack = haystack.toLowerCase();
  const lowerQuery = query.toLowerCase();
  let count = 0;
  let from = 0;
  let idx = lowerHaystack.indexOf(lowerQuery, from);
  while (idx !== -1) {
    count += 1;
    from = idx + lowerQuery.length;
    idx = lowerHaystack.indexOf(lowerQuery, from);
  }
  return count;
}

export function buildLocalFindMatches(
  messages: readonly WorkbenchMessage[],
  query: string,
  showHarnessMessages: boolean,
): FindMessageMatch[] {
  if (!query.trim()) return [];
  const matches: FindMessageMatch[] = [];
  for (const message of messages) {
    const visible = visibleTranscriptText(message, showHarnessMessages);
    const count = countSubstringMatches(visible, query);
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

/** Split plain text (such as a notify pill body) into highlighted segments. */
export function splitTextForFind(
  text: string,
  query: string,
  activeOccurrence: number | null,
): FindTextSegment[] {
  if (!text || !query.trim()) return text ? [{ text, kind: 'plain' }] : [];
  const lowerText = text.toLowerCase();
  const lowerQuery = query.toLowerCase();
  const segments: FindTextSegment[] = [];
  let from = 0;
  let occurrence = 0;
  let idx = lowerText.indexOf(lowerQuery, from);

  while (idx !== -1) {
    if (idx > from) segments.push({ text: text.slice(from, idx), kind: 'plain' });
    const isActive = activeOccurrence !== null && occurrence === activeOccurrence;
    segments.push({
      text: text.slice(idx, idx + query.length),
      kind: isActive ? 'active' : 'match',
    });
    occurrence += 1;
    from = idx + query.length;
    idx = lowerText.indexOf(lowerQuery, from);
  }

  if (from < text.length) segments.push({ text: text.slice(from), kind: 'plain' });
  return segments;
}

// ── HAST rehype plugin for React-native Markdown find highlights ──────────────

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

function isSkippedAnchor(node: HastNode): boolean {
  if (node.tagName !== 'a') return false;
  const href = typeof node.properties?.href === 'string' ? node.properties.href : '';
  return href.startsWith('avibe-mention:') || href.startsWith('avibe-secret:');
}

interface TextSlot {
  parent: HastNode;
  node: HastNode;
  start: number;
  end: number;
}

function collectBlockTextSlots(node: HastNode, slots: TextSlot[], cursor: { offset: number }): void {
  if (!Array.isArray(node.children)) return;
  for (const child of node.children) {
    if (child.type === 'text' && typeof child.value === 'string' && child.value.length > 0) {
      const start = cursor.offset;
      const end = start + child.value.length;
      slots.push({ parent: node, node: child, start, end });
      cursor.offset = end;
    } else if (child.type === 'element') {
      const tag = child.tagName ?? '';
      if (SKIPPED_TAGS.has(tag) || isSkippedAnchor(child)) continue;
      // Nested block inside a block (e.g. <p> inside <li> or <blockquote>) is processed on its own pass.
      if (BLOCK_TAGS.has(tag)) continue;
      collectBlockTextSlots(child, slots, cursor);
    }
  }
}

function highlightBlock(
  block: HastNode,
  lowerQuery: string,
  queryLen: number,
  activeOccurrence: number | null,
  occurrenceRef: { count: number },
): void {
  const slots: TextSlot[] = [];
  collectBlockTextSlots(block, slots, { offset: 0 });
  if (slots.length === 0) return;

  const combinedLower = slots.map((slot) => (slot.node.value ?? '').toLowerCase()).join('');
  const ranges: Array<{ start: number; end: number; active: boolean }> = [];
  let from = 0;
  let idx = combinedLower.indexOf(lowerQuery, from);
  while (idx !== -1) {
    const active = activeOccurrence !== null && occurrenceRef.count === activeOccurrence;
    ranges.push({ start: idx, end: idx + queryLen, active });
    occurrenceRef.count += 1;
    from = idx + queryLen;
    idx = combinedLower.indexOf(lowerQuery, from);
  }
  if (ranges.length === 0) return;

  for (const slot of slots) {
    const overlapping = ranges.filter((r) => r.end > slot.start && r.start < slot.end);
    if (overlapping.length === 0 || !Array.isArray(slot.parent.children)) continue;
    const raw = slot.node.value ?? '';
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
}

/**
 * Rehype plugin that wraps case-insensitive occurrences of `query` in `<mark>` elements
 * inside rendered Markdown text, supporting matches across inline formatting (e.g. `**bold** text`)
 * while leaving mention/secret chip anchors and link URLs untouched.
 */
export function rehypeFindHighlights(query: string, activeOccurrence: number | null) {
  const trimmed = query.trim();
  const lowerQuery = query.toLowerCase();
  const queryLen = query.length;
  return () => (tree: HastNode) => {
    if (!trimmed) return;
    const occurrenceRef = { count: 0 };
    const visit = (node: HastNode) => {
      if (node.type === 'element') {
        const tag = node.tagName ?? '';
        if (SKIPPED_TAGS.has(tag) || isSkippedAnchor(node)) return;
        if (BLOCK_TAGS.has(tag)) {
          highlightBlock(node, lowerQuery, queryLen, activeOccurrence, occurrenceRef);
        }
      }
      if (!Array.isArray(node.children)) return;
      for (const child of node.children) {
        if (child.type === 'element') visit(child);
      }
    };
    visit(tree);
  };
}
