// Bounded client-side line diff for Information cocoon rewrite log entries.
// Strips common prefix/suffix first (O(N)), then runs a budgeted LCS on the
// changed middle so huge entries (up to 1 MB per side) never freeze the UI.

export const MAX_DIFF_TOTAL_LINES = 1600;
export const MAX_DIFF_DP_CELLS = 500_000;
export const DEFAULT_CONTEXT_LINES = 2;
export const MIN_FOLD_LINES = 6;

export type UnifiedDiffItem =
  | { kind: 'context'; text: string; beforeLine: number; afterLine: number }
  | { kind: 'removed'; text: string; beforeLine: number }
  | { kind: 'added'; text: string; afterLine: number }
  | { kind: 'fold'; id: string; count: number; lines: { text: string; beforeLine: number; afterLine: number }[] };

export type SideBySideDiffItem =
  | { kind: 'context'; text: string; beforeLine: number; afterLine: number }
  | { kind: 'change'; before: string | null; after: string | null; beforeLine: number | null; afterLine: number | null }
  | { kind: 'fold'; id: string; count: number; lines: { text: string; beforeLine: number; afterLine: number }[] };

export type BoundedLineDiffResult = {
  tooLarge: boolean;
  totalLines: number;
  hasChanges: boolean;
  unified: UnifiedDiffItem[];
  sideBySide: SideBySideDiffItem[];
};

type RawOp =
  | { kind: 'context'; text: string; beforeLine: number; afterLine: number }
  | { kind: 'removed'; text: string; beforeLine: number }
  | { kind: 'added'; text: string; afterLine: number };

function splitLines(text: string): string[] {
  if (!text) return [];
  return text.replace(/\r\n/g, '\n').split('\n');
}

function computeRawOps(before: string[], after: string[]): RawOp[] | null {
  let prefix = 0;
  const minLen = Math.min(before.length, after.length);
  while (prefix < minLen && before[prefix] === after[prefix]) {
    prefix += 1;
  }

  let suffix = 0;
  while (
    suffix < minLen - prefix
    && before[before.length - 1 - suffix] === after[after.length - 1 - suffix]
  ) {
    suffix += 1;
  }

  const midBefore = before.slice(prefix, before.length - suffix);
  const midAfter = after.slice(prefix, after.length - suffix);
  const m = midBefore.length;
  const n = midAfter.length;

  if (m * n > MAX_DIFF_DP_CELLS) {
    return null;
  }

  const ops: RawOp[] = [];
  for (let i = 0; i < prefix; i += 1) {
    ops.push({ kind: 'context', text: before[i], beforeLine: i + 1, afterLine: i + 1 });
  }

  if (m === 0) {
    for (let j = 0; j < n; j += 1) {
      ops.push({ kind: 'added', text: midAfter[j], afterLine: prefix + j + 1 });
    }
  } else if (n === 0) {
    for (let i = 0; i < m; i += 1) {
      ops.push({ kind: 'removed', text: midBefore[i], beforeLine: prefix + i + 1 });
    }
  } else {
    // Classic DP LCS table over a flat Int32Array for low allocation overhead.
    const cols = n + 1;
    const dp = new Int32Array((m + 1) * cols);
    for (let i = m - 1; i >= 0; i -= 1) {
      const rowOffset = i * cols;
      const nextRowOffset = (i + 1) * cols;
      for (let j = n - 1; j >= 0; j -= 1) {
        if (midBefore[i] === midAfter[j]) {
          dp[rowOffset + j] = dp[nextRowOffset + j + 1] + 1;
        } else {
          const down = dp[nextRowOffset + j];
          const right = dp[rowOffset + j + 1];
          dp[rowOffset + j] = down >= right ? down : right;
        }
      }
    }

    let i = 0;
    let j = 0;
    while (i < m && j < n) {
      if (midBefore[i] === midAfter[j]) {
        ops.push({
          kind: 'context',
          text: midBefore[i],
          beforeLine: prefix + i + 1,
          afterLine: prefix + j + 1,
        });
        i += 1;
        j += 1;
      } else if (dp[(i + 1) * cols + j] >= dp[i * cols + j + 1]) {
        ops.push({ kind: 'removed', text: midBefore[i], beforeLine: prefix + i + 1 });
        i += 1;
      } else {
        ops.push({ kind: 'added', text: midAfter[j], afterLine: prefix + j + 1 });
        j += 1;
      }
    }
    while (i < m) {
      ops.push({ kind: 'removed', text: midBefore[i], beforeLine: prefix + i + 1 });
      i += 1;
    }
    while (j < n) {
      ops.push({ kind: 'added', text: midAfter[j], afterLine: prefix + j + 1 });
      j += 1;
    }
  }

  for (let k = 0; k < suffix; k += 1) {
    const beforeIdx = before.length - suffix + k;
    const afterIdx = after.length - suffix + k;
    ops.push({
      kind: 'context',
      text: before[beforeIdx],
      beforeLine: beforeIdx + 1,
      afterLine: afterIdx + 1,
    });
  }

  return ops;
}

function foldUnifiedOps(ops: RawOp[], contextLines: number): UnifiedDiffItem[] {
  const result: UnifiedDiffItem[] = [];
  let foldSeq = 0;
  let idx = 0;

  while (idx < ops.length) {
    if (ops[idx].kind !== 'context') {
      result.push(ops[idx]);
      idx += 1;
      continue;
    }

    const start = idx;
    while (idx < ops.length && ops[idx].kind === 'context') {
      idx += 1;
    }
    const run = ops.slice(start, idx) as Extract<RawOp, { kind: 'context' }>[];
    const atStart = start === 0;
    const atEnd = idx === ops.length;
    const keepHead = atStart ? Math.min(contextLines, run.length) : contextLines;
    const keepTail = atEnd ? Math.min(contextLines, run.length) : contextLines;
    const foldCount = run.length - keepHead - keepTail;

    if (foldCount >= MIN_FOLD_LINES) {
      for (let k = 0; k < keepHead; k += 1) result.push(run[k]);
      const hidden = run.slice(keepHead, run.length - keepTail).map((line) => ({
        text: line.text,
        beforeLine: line.beforeLine,
        afterLine: line.afterLine,
      }));
      foldSeq += 1;
      result.push({ kind: 'fold', id: `fold-${foldSeq}`, count: hidden.length, lines: hidden });
      for (let k = run.length - keepTail; k < run.length; k += 1) result.push(run[k]);
    } else {
      for (const line of run) result.push(line);
    }
  }

  return result;
}

function buildSideBySide(unified: UnifiedDiffItem[]): SideBySideDiffItem[] {
  const rows: SideBySideDiffItem[] = [];
  let idx = 0;

  while (idx < unified.length) {
    const item = unified[idx];
    if (item.kind === 'context' || item.kind === 'fold') {
      rows.push(item);
      idx += 1;
      continue;
    }

    const removed: Extract<UnifiedDiffItem, { kind: 'removed' }>[] = [];
    const added: Extract<UnifiedDiffItem, { kind: 'added' }>[] = [];
    while (idx < unified.length && (unified[idx].kind === 'removed' || unified[idx].kind === 'added')) {
      const current = unified[idx];
      if (current.kind === 'removed') removed.push(current);
      else if (current.kind === 'added') added.push(current);
      idx += 1;
    }

    const pairs = Math.max(removed.length, added.length);
    for (let k = 0; k < pairs; k += 1) {
      const left = removed[k];
      const right = added[k];
      rows.push({
        kind: 'change',
        before: left ? left.text : null,
        after: right ? right.text : null,
        beforeLine: left ? left.beforeLine : null,
        afterLine: right ? right.afterLine : null,
      });
    }
  }

  return rows;
}

export function computeBoundedLineDiff(
  beforeText: string,
  afterText: string,
  options: { contextLines?: number } = {},
): BoundedLineDiffResult {
  const before = splitLines(beforeText);
  const after = splitLines(afterText);
  const totalLines = before.length + after.length;

  if (totalLines > MAX_DIFF_TOTAL_LINES) {
    return {
      tooLarge: true,
      totalLines,
      hasChanges: beforeText !== afterText,
      unified: [],
      sideBySide: [],
    };
  }

  const rawOps = computeRawOps(before, after);
  if (!rawOps) {
    return {
      tooLarge: true,
      totalLines,
      hasChanges: beforeText !== afterText,
      unified: [],
      sideBySide: [],
    };
  }

  const hasChanges = rawOps.some((op) => op.kind !== 'context');
  const unified = foldUnifiedOps(rawOps, options.contextLines ?? DEFAULT_CONTEXT_LINES);
  const sideBySide = buildSideBySide(unified);

  return {
    tooLarge: false,
    totalLines,
    hasChanges,
    unified,
    sideBySide,
  };
}
