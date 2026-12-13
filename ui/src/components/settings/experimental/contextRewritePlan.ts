// Pure in-memory pending edit plan for the Vibey context editor.
// Owns conversation-only changes (edit parts, delete blocks, insert messages),
// deterministic backend Change[] serialization, local validation matching
// modules/agents/vibey/context_edit.py, and meter position math.
import type {
  ContextRewriteBlock,
  ContextRewriteChange,
} from './contextRewriteApi';

export type PendingInsert = {
  /** Client-only synthetic identifier (`ins_<n>`). Never sent to the server. */
  tempId: string;
  /** Original conversation block ID to insert before, or `null` to append at the end. */
  before: string | null;
  role: 'user' | 'assistant';
  text: string;
};

export type ContextEditPlan = {
  /** Deleted original conversation block IDs. */
  deletedIds: string[];
  /** Part-index edits keyed by original block ID -> part index -> replacement text. */
  edits: Record<string, Record<number, string>>;
  /** Inserted messages in submission order (relative order within the same `before` slot is preserved). */
  inserts: PendingInsert[];
};

export const EMPTY_EDIT_PLAN: ContextEditPlan = {
  deletedIds: [],
  edits: {},
  inserts: [],
};

export type ContextPlanValidationError =
  | 'empty_conversation'
  | 'first_must_be_user'
  | 'empty_edit_text';

export type ProjectedRow =
  | {
    kind: 'block';
    id: string;
    block: ContextRewriteBlock;
    change: 'deleted' | 'edited' | null;
    preview: string;
    estimatedTokens: number;
  }
  | {
    kind: 'insert';
    id: string;
    insert: PendingInsert;
    change: 'inserted';
    preview: string;
    estimatedTokens: number;
  };

export type SystemGroupKey = 'builtin' | 'agents_md' | 'skills' | 'mcp' | 'custom';

export function classifySystemBlock(block: ContextRewriteBlock): SystemGroupKey {
  if (block.origin !== 'person') return 'builtin';
  switch (block.source_kind) {
    case 'instruction_file':
      return 'agents_md';
    case 'skills_catalog':
      return 'skills';
    case 'mcp_catalog':
      return 'mcp';
    case 'agent_instructions':
      return 'custom';
    default:
      break;
  }
  if (block.id.startsWith('file:')) return 'agents_md';
  if (block.id === 'skills-catalog') return 'skills';
  if (block.id === 'mcp-catalog') return 'mcp';
  if (block.id === 'agent-instructions') return 'custom';
  return 'custom';
}

export function estimateCharsTokens(text: string): number {
  const trimmed = text.trim();
  if (!trimmed) return 0;
  return Math.max(1, Math.ceil(trimmed.length / 3));
}

export function isBlockDeleted(plan: ContextEditPlan, blockId: string): boolean {
  return plan.deletedIds.includes(blockId);
}

export function isBlockEdited(plan: ContextEditPlan, blockId: string): boolean {
  if (isBlockDeleted(plan, blockId)) return false;
  const parts = plan.edits[blockId];
  return Boolean(parts && Object.keys(parts).length > 0);
}

export function planCounts(plan: ContextEditPlan): {
  deleted: number;
  edited: number;
  inserted: number;
  total: number;
} {
  const deletedSet = new Set(plan.deletedIds);
  const deleted = deletedSet.size;
  let edited = 0;
  for (const [id, parts] of Object.entries(plan.edits)) {
    if (!deletedSet.has(id) && Object.keys(parts).length > 0) edited += 1;
  }
  const inserted = plan.inserts.length;
  return { deleted, edited, inserted, total: deleted + edited + inserted };
}

export function toggleBlockDelete(plan: ContextEditPlan, blockId: string): ContextEditPlan {
  if (plan.deletedIds.includes(blockId)) {
    return {
      ...plan,
      deletedIds: plan.deletedIds.filter((id) => id !== blockId),
    };
  }
  return {
    ...plan,
    deletedIds: [...plan.deletedIds, blockId],
  };
}

export function markBlocksDeleted(plan: ContextEditPlan, blockIds: readonly string[]): ContextEditPlan {
  if (blockIds.length === 0) return plan;
  const next = new Set(plan.deletedIds);
  let changed = false;
  for (const id of blockIds) {
    if (!next.has(id)) {
      next.add(id);
      changed = true;
    }
  }
  if (!changed) return plan;
  return { ...plan, deletedIds: [...next] };
}

export function setPartEdit(
  plan: ContextEditPlan,
  blockId: string,
  partIndex: number,
  nextText: string,
  originalText: string,
): ContextEditPlan {
  const existing = plan.edits[blockId] ?? {};
  if (nextText === originalText) {
    if (!(partIndex in existing)) return plan;
    const nextParts = { ...existing };
    delete nextParts[partIndex];
    const nextEdits = { ...plan.edits };
    if (Object.keys(nextParts).length === 0) {
      delete nextEdits[blockId];
    } else {
      nextEdits[blockId] = nextParts;
    }
    return { ...plan, edits: nextEdits };
  }
  if (existing[partIndex] === nextText) return plan;
  return {
    ...plan,
    edits: {
      ...plan.edits,
      [blockId]: {
        ...existing,
        [partIndex]: nextText,
      },
    },
  };
}

export function addInsert(
  plan: ContextEditPlan,
  entry: PendingInsert,
  afterInsertTempId?: string | null,
): ContextEditPlan {
  if (afterInsertTempId) {
    const idx = plan.inserts.findIndex((item) => item.tempId === afterInsertTempId);
    if (idx >= 0) {
      const next = [...plan.inserts];
      next.splice(idx + 1, 0, entry);
      return { ...plan, inserts: next };
    }
  }
  return { ...plan, inserts: [...plan.inserts, entry] };
}

export function updateInsertText(plan: ContextEditPlan, tempId: string, text: string): ContextEditPlan {
  return {
    ...plan,
    inserts: plan.inserts.map((item) => (item.tempId === tempId ? { ...item, text } : item)),
  };
}

export function removeInsert(plan: ContextEditPlan, tempId: string): ContextEditPlan {
  return {
    ...plan,
    inserts: plan.inserts.filter((item) => item.tempId !== tempId),
  };
}

/**
 * Given the ordered list of original conversation blocks, compute the backend
 * `before` anchor for inserting immediately after `afterId`.
 * - If `afterId` is an original block, `before` is the next original block's ID, or `null` at the tail.
 * - If `afterId` is a pending insert, `before` reuses that insert's `before` anchor (and inserts after it).
 */
export function resolveInsertAnchor(
  conversationBlocks: readonly ContextRewriteBlock[],
  plan: ContextEditPlan,
  afterId: string,
): { before: string | null; afterInsertTempId: string | null } {
  const existingInsert = plan.inserts.find((item) => item.tempId === afterId);
  if (existingInsert) {
    return { before: existingInsert.before, afterInsertTempId: existingInsert.tempId };
  }
  const idx = conversationBlocks.findIndex((block) => block.id === afterId);
  if (idx < 0 || idx === conversationBlocks.length - 1) {
    return { before: null, afterInsertTempId: null };
  }
  return { before: conversationBlocks[idx + 1].id, afterInsertTempId: null };
}

/**
 * Project the conversation list with pending edits, deletions, and inserts in reading order.
 */
export function projectConversation(
  conversationBlocks: readonly ContextRewriteBlock[],
  plan: ContextEditPlan,
): ProjectedRow[] {
  const deletedSet = new Set(plan.deletedIds);
  const byBefore = new Map<string | null, PendingInsert[]>();
  for (const ins of plan.inserts) {
    const bucket = byBefore.get(ins.before) ?? [];
    bucket.push(ins);
    byBefore.set(ins.before, bucket);
  }
  const rows: ProjectedRow[] = [];
  for (const block of conversationBlocks) {
    const beforeInserts = byBefore.get(block.id);
    if (beforeInserts) {
      for (const ins of beforeInserts) {
        rows.push({
          kind: 'insert',
          id: ins.tempId,
          insert: ins,
          change: 'inserted',
          preview: ins.text.slice(0, 160),
          estimatedTokens: estimateCharsTokens(ins.text),
        });
      }
    }
    const deleted = deletedSet.has(block.id);
    const partEdits = !deleted ? plan.edits[block.id] : undefined;
    const edited = Boolean(partEdits && Object.keys(partEdits).length > 0);
    let preview = block.preview;
    let estimatedTokens = block.estimated_tokens;
    if (edited && partEdits) {
      const firstReplacement = Object.values(partEdits)[0];
      if (typeof firstReplacement === 'string') {
        preview = firstReplacement.slice(0, 160);
        estimatedTokens = Math.max(1, estimateCharsTokens(firstReplacement));
      }
    }
    rows.push({
      kind: 'block',
      id: block.id,
      block,
      change: deleted ? 'deleted' : edited ? 'edited' : null,
      preview,
      estimatedTokens,
    });
  }
  const tailInserts = byBefore.get(null);
  if (tailInserts) {
    for (const ins of tailInserts) {
      rows.push({
        kind: 'insert',
        id: ins.tempId,
        insert: ins,
        change: 'inserted',
        preview: ins.text.slice(0, 160),
        estimatedTokens: estimateCharsTokens(ins.text),
      });
    }
  }
  return rows;
}

/**
 * True when inserting immediately after `afterId` will land at the very first
 * surviving non-memo position (or position 0 if nothing survives before it),
 * where the first message must be a user message.
 */
export function isInsertFirstPosition(
  conversationBlocks: readonly ContextRewriteBlock[],
  plan: ContextEditPlan,
  afterId: string,
): boolean {
  const projected = projectConversation(conversationBlocks, plan);
  for (const row of projected) {
    if (row.id === afterId) {
      // If the block we're inserting after is a memo (summary) or deleted, and
      // nothing else survived before it, treat as first-message slot.
      if (row.kind === 'block' && (row.block.kind === 'memo' || row.change === 'deleted')) {
        return true;
      }
      return false;
    }
    if (row.kind === 'insert') return false;
    if (row.change !== 'deleted' && row.block.kind !== 'memo') return false;
  }
  return projected.every((row) => row.kind === 'block' && row.change === 'deleted');
}

/**
 * Serialize pending conversation edits to backend `Change[]` in deterministic order.
 */
export function buildBackendChanges(
  conversationBlocks: readonly ContextRewriteBlock[],
  plan: ContextEditPlan,
): ContextRewriteChange[] {
  const knownIds = new Set(conversationBlocks.map((block) => block.id));
  const deletedSet = new Set(plan.deletedIds.filter((id) => knownIds.has(id)));
  const changes: ContextRewriteChange[] = [];

  for (const id of deletedSet) {
    changes.push({ op: 'delete', id });
  }
  for (const block of conversationBlocks) {
    if (deletedSet.has(block.id)) continue;
    const parts = plan.edits[block.id];
    if (!parts) continue;
    const indices = Object.keys(parts)
      .map((key) => Number(key))
      .filter((num) => Number.isInteger(num) && num >= 0)
      .sort((a, b) => a - b);
    for (const part of indices) {
      changes.push({ op: 'replace', id: block.id, part, text: parts[part] });
    }
  }
  for (const ins of plan.inserts) {
    const anchor = ins.before === null || knownIds.has(ins.before) ? ins.before : null;
    changes.push({ op: 'insert', before: anchor, role: ins.role, text: ins.text });
  }
  return changes;
}

/**
 * Validate the current plan locally before calling preview-edit or save.
 */
export function validatePlan(
  conversationBlocks: readonly ContextRewriteBlock[],
  plan: ContextEditPlan,
  hasMorePages: boolean,
): ContextPlanValidationError | null {
  const deletedSet = new Set(plan.deletedIds);
  for (const [id, parts] of Object.entries(plan.edits)) {
    if (deletedSet.has(id)) continue;
    for (const text of Object.values(parts)) {
      if (!text.trim()) return 'empty_edit_text';
    }
  }
  for (const ins of plan.inserts) {
    if (!ins.text.trim()) return 'empty_edit_text';
  }
  const projected = projectConversation(conversationBlocks, plan);
  const surviving = projected.filter((row) => row.kind === 'insert' || row.change !== 'deleted');
  if (conversationBlocks.length > 0 && surviving.length === 0 && !hasMorePages) {
    return 'empty_conversation';
  }
  const first = surviving[0];
  if (first) {
    if (first.kind === 'insert' && first.insert.role !== 'user') {
      return 'first_must_be_user';
    }
    if (first.kind === 'block' && first.block.kind !== 'user' && first.block.kind !== 'memo') {
      return 'first_must_be_user';
    }
  }
  return null;
}

/**
 * Reconcile a pending plan after refreshing the block list on `stale_head`.
 * Keeps edits and deletes for original blocks that still exist, and keeps inserts
 * (re-anchoring to tail if their `before` block vanished).
 */
export function reconcilePlanAfterRefresh(
  plan: ContextEditPlan,
  freshBlocks: readonly ContextRewriteBlock[],
): ContextEditPlan {
  const liveConversationIds = new Set(
    freshBlocks.filter((block) => block.kind !== 'system').map((block) => block.id),
  );
  const deletedIds = plan.deletedIds.filter((id) => liveConversationIds.has(id));
  const edits: Record<string, Record<number, string>> = {};
  for (const [id, parts] of Object.entries(plan.edits)) {
    if (liveConversationIds.has(id) && Object.keys(parts).length > 0) {
      edits[id] = parts;
    }
  }
  const inserts = plan.inserts.map((ins) => ({
    ...ins,
    before: ins.before !== null && liveConversationIds.has(ins.before) ? ins.before : null,
  }));
  return { deletedIds, edits, inserts };
}

/**
 * Compute the 0..1 normalized position of the earliest pending change along the
 * full context bar (`locked` + `system` + `conversation`), or `null` when clean.
 */
export function computeMeterChangeAt(
  systemTokens: number,
  conversationBlocks: readonly ContextRewriteBlock[],
  plan: ContextEditPlan,
): number | null {
  const counts = planCounts(plan);
  if (counts.total === 0) return null;
  const projected = projectConversation(conversationBlocks, plan);
  const totalConvTokens = conversationBlocks.reduce((sum, block) => sum + Math.max(0, block.estimated_tokens), 0);
  const totalTokens = Math.max(1, systemTokens + totalConvTokens);
  let beforeChange = systemTokens;
  for (const row of projected) {
    if (row.kind === 'insert' || row.change !== null) {
      return Math.min(0.98, Math.max(0.02, beforeChange / totalTokens));
    }
    beforeChange += Math.max(0, row.block.estimated_tokens);
  }
  return null;
}
