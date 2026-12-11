import type { AgentGraphEdge, AgentGraphNode, AgentGraphResult, AgentGraphTriggerNode } from '../../lib/agentGraph';
import type { RunningAgent } from '../../context/ApiContext';

export type GraphPayload = AgentGraphResult & { live_unreachable?: boolean };

/**
 * Fast structural equality for JSON-shaped API payloads so unchanged SSE / poll
 * responses can preserve React state references and skip downstream Dagre
 * layouts and React Flow node rebuilds.
 */
export function isJsonEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') return false;
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (!isJsonEqual(a[i], b[i])) return false;
    }
    return true;
  }
  const objA = a as Record<string, unknown>;
  const objB = b as Record<string, unknown>;
  const keysA = Object.keys(objA);
  const keysB = Object.keys(objB);
  if (keysA.length !== keysB.length) return false;
  for (let i = 0; i < keysA.length; i += 1) {
    const key = keysA[i];
    if (!Object.prototype.hasOwnProperty.call(objB, key)) return false;
    if (!isJsonEqual(objA[key], objB[key])) return false;
  }
  return true;
}

function reconcileListByKey<T>(
  prev: readonly T[] | undefined,
  next: readonly T[],
  keyOf: (item: T) => string,
): T[] {
  if (!prev) return next as T[];
  if (prev.length === 0 && next.length === 0) return prev as T[];
  const prevByKey = new Map<string, T>();
  for (let i = 0; i < prev.length; i += 1) {
    prevByKey.set(keyOf(prev[i]), prev[i]);
  }
  let allSame = prev.length === next.length;
  const out = new Array<T>(next.length);
  for (let i = 0; i < next.length; i += 1) {
    const candidate = next[i];
    const existing = prevByKey.get(keyOf(candidate));
    if (existing !== undefined && isJsonEqual(existing, candidate)) {
      out[i] = existing;
      if (allSame && prev[i] !== existing) allSame = false;
    } else {
      out[i] = candidate;
      allSame = false;
    }
  }
  return allSame ? (prev as T[]) : out;
}

const triggerKey = (tr: AgentGraphTriggerNode): string => tr.definition_id;
const edgeKey = (e: AgentGraphEdge): string => `${e.kind}:${e.from}->${e.to}`;
const orphanKey = (o: RunningAgent): string =>
  `${o.backend}:${o.composite_key ?? ''}:${o.base_session_id ?? ''}:${o.pid ?? ''}:${o.state}`;

/**
 * Bucket matching `formatRelativeTime` so inactive graph nodes only break
 * structural equality on a poll when their visible relative-time label changes.
 */
export function relativeTimeBucket(iso: string | null | undefined, now: number): string {
  if (!iso) return '';
  const then = Date.parse(iso);
  if (!Number.isFinite(then)) return iso;
  const diffSec = Math.round((now - then) / 1000);
  if (diffSec < 60) return 'now';
  const mins = Math.round(diffSec / 60);
  if (mins < 60) return `m:${mins}`;
  const hours = Math.round(mins / 60);
  if (hours < 24) return `h:${hours}`;
  const days = Math.round(hours / 24);
  if (days < 7) return `d:${days}`;
  return iso.slice(0, 10);
}

function reconcileNodes(
  prev: readonly AgentGraphNode[] | undefined,
  next: readonly AgentGraphNode[],
  prevNow: number,
  nextNow: number,
): AgentGraphNode[] {
  if (!prev) return next as AgentGraphNode[];
  if (prev.length === 0 && next.length === 0) return prev as AgentGraphNode[];
  const prevByKey = new Map<string, AgentGraphNode>();
  for (let i = 0; i < prev.length; i += 1) {
    prevByKey.set(prev[i].session_id, prev[i]);
  }
  let allSame = prev.length === next.length;
  const out = new Array<AgentGraphNode>(next.length);
  for (let i = 0; i < next.length; i += 1) {
    const candidate = next[i];
    const existing = prevByKey.get(candidate.session_id);
    const ts = candidate.last_active_at ?? candidate.created_at;
    const relativeTimeStable =
      candidate.live ||
      relativeTimeBucket(ts, prevNow) === relativeTimeBucket(ts, nextNow);
    if (existing !== undefined && relativeTimeStable && isJsonEqual(existing, candidate)) {
      out[i] = existing;
      if (allSame && prev[i] !== existing) allSame = false;
    } else {
      out[i] = candidate;
      allSame = false;
    }
  }
  return allSame ? (prev as AgentGraphNode[]) : out;
}

/**
 * Reconcile a fresh `/api/agents-graph` response against the previous payload.
 * Unchanged nodes, triggers, and edges retain object identity; a completely
 * unchanged payload (whose inactive-node relative-time buckets have not moved)
 * returns `prev` by reference so `setGraph` bails out.
 */
export function reconcileGraphPayload(
  prev: GraphPayload | null,
  next: GraphPayload,
  prevNow = 0,
  nextNow = 0,
): GraphPayload {
  if (!prev) return next;
  const nextNodes = next.nodes ?? [];
  const nextTriggers = next.trigger_nodes ?? [];
  const nextEdges = next.edges ?? [];

  const nodes = reconcileNodes(prev.nodes, nextNodes, prevNow, nextNow);
  const trigger_nodes = reconcileListByKey(prev.trigger_nodes, nextTriggers, triggerKey);
  const edges = reconcileListByKey(prev.edges, nextEdges, edgeKey);
  const countsSame = isJsonEqual(prev.counts, next.counts);

  if (
    nodes === prev.nodes &&
    trigger_nodes === prev.trigger_nodes &&
    edges === prev.edges &&
    countsSame &&
    prev.truncated === next.truncated &&
    prev.live_unreachable === next.live_unreachable &&
    prev.window === next.window &&
    prev.ok === next.ok
  ) {
    return prev;
  }

  return {
    ...next,
    nodes,
    trigger_nodes,
    edges,
    counts: countsSame ? prev.counts : next.counts,
  };
}

/**
 * Preserve the previous `orphans` array reference when a poll returns the exact
 * same session-less process list (especially empty `[]` → `[]`).
 */
export function reconcileOrphans(prev: RunningAgent[], next: RunningAgent[]): RunningAgent[] {
  return reconcileListByKey(prev, next, orphanKey);
}
