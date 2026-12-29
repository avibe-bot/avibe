// Very large or deeply nested Markdown is shown as plain text.
// Single-pass, fence-aware pre-parse scan so ordinary long answers keep normal
// Markdown formatting while staying fast and monotonic across streaming chunks.

export const MARKDOWN_BOUNDS = {
  maxChars: 200_000,
  maxBlockDepth: 24,
  maxBlockContainers: 6_000,
  maxTableCells: 20_000,
  maxEmphasisUnitsPerBlock: 400,
  maxBracketDepth: 24,
  maxLinkOpenersPerBlock: 400,
  // The parser looks back or ahead over its whole paragraph for each of these, so their number is what a paragraph costs.
  maxMarksPerBlock: 1_500,
  maxLinkedBrackets: 2_000,
  maxFootnoteRefs: 200,
} as const;

export type MarkdownBoundReason =
  | 'chars'
  | 'block-depth'
  | 'block-containers'
  | 'table-cells'
  | 'emphasis'
  | 'bracket-depth'
  | 'link-openers'
  | 'marks'
  | 'linked-brackets'
  | 'footnotes';

const CH_TAB = 9;
const CH_LF = 10;
const CH_CR = 13;
const CH_SPACE = 32;
const CH_HASH = 35;
const CH_LPAREN = 40;
const CH_RPAREN = 41;
const CH_STAR = 42;
const CH_PLUS = 43;
const CH_DASH = 45;
const CH_DOT = 46;
const CH_0 = 48;
const CH_9 = 57;
const CH_COLON = 58;
const CH_GT = 62;
const CH_A = 65;
const CH_Z = 90;
const CH_LBRACKET = 91;
const CH_BACKSLASH = 92;
const CH_RBRACKET = 93;
const CH_CARET = 94;
const CH_UNDERSCORE = 95;
const CH_BACKTICK = 96;
const CH_a = 97;
const CH_z = 122;
const CH_PIPE = 124;
const CH_TILDE = 126;

const MARKS = new Set([...'[]<*_~`&\\|!-'].map(c => c.charCodeAt(0)));

function isSpaceOrTab(code: number): boolean {
  return code === CH_SPACE || code === CH_TAB;
}

function isWhitespaceCode(code: number): boolean {
  return code === CH_SPACE || code === CH_TAB || code === CH_LF || code === CH_CR || code === 12 || code === 11;
}

function isAsciiAlnum(code: number): boolean {
  return (
    (code >= CH_0 && code <= CH_9) ||
    (code >= CH_A && code <= CH_Z) ||
    (code >= CH_a && code <= CH_z)
  );
}

function isThematicBreak(text: string, start: number, end: number): boolean {
  if (start >= end) return false;
  const marker = text.charCodeAt(start);
  if (marker !== CH_DASH && marker !== CH_STAR && marker !== CH_UNDERSCORE) return false;
  let count = 0;
  for (let i = start; i < end; i += 1) {
    const c = text.charCodeAt(i);
    if (c === marker) {
      count += 1;
    } else if (c !== CH_SPACE && c !== CH_TAB) {
      return false;
    }
  }
  return count >= 3;
}

function isAtxHeading(text: string, start: number, end: number, hasLineBreak: boolean): boolean {
  if (start >= end || text.charCodeAt(start) !== CH_HASH) return false;
  let i = start;
  let hashes = 0;
  while (i < end && text.charCodeAt(i) === CH_HASH) {
    hashes += 1;
    i += 1;
  }
  if (hashes < 1 || hashes > 6) return false;
  return (i === end && hasLineBreak) || (i < end && isSpaceOrTab(text.charCodeAt(i)));
}

function matchOpeningFenceLen(text: string, start: number, end: number): number {
  if (start >= end) return 0;
  const ch = text.charCodeAt(start);
  if (ch !== CH_BACKTICK && ch !== CH_TILDE) return 0;
  let i = start;
  while (i < end && text.charCodeAt(i) === ch) i += 1;
  const len = i - start;
  if (len < 3) return 0;
  if (ch === CH_BACKTICK) {
    for (let j = i; j < end; j += 1) {
      if (text.charCodeAt(j) === CH_BACKTICK) return 0;
    }
  }
  return len;
}

function isClosingFence(
  text: string,
  start: number,
  end: number,
  fenceChar: number,
  fenceLen: number,
): boolean {
  let i = start;
  let count = 0;
  while (i < end && text.charCodeAt(i) === fenceChar) {
    count += 1;
    i += 1;
  }
  if (count < fenceLen) return false;
  while (i < end) {
    const c = text.charCodeAt(i);
    if (c !== CH_SPACE && c !== CH_TAB) return false;
    i += 1;
  }
  return true;
}

/** Return the byte width of a list marker at `start`, or 0 when none matches. */
function matchListMarkerWidth(text: string, start: number, end: number, hasLineBreak: boolean): number {
  if (start >= end) return 0;
  const c = text.charCodeAt(start);
  if (c === CH_DASH || c === CH_STAR || c === CH_PLUS) {
    const next = start + 1;
    return (next === end && hasLineBreak) || (next < end && isSpaceOrTab(text.charCodeAt(next))) ? 1 : 0;
  }
  if (c >= CH_0 && c <= CH_9) {
    let i = start;
    let digits = 0;
    while (i < end && digits < 9) {
      const d = text.charCodeAt(i);
      if (d < CH_0 || d > CH_9) break;
      digits += 1;
      i += 1;
    }
    if (i < end) {
      const sep = text.charCodeAt(i);
      if (sep === CH_DOT || sep === CH_RPAREN) {
        const next = i + 1;
        if ((next === end && hasLineBreak) || (next < end && isSpaceOrTab(text.charCodeAt(next)))) {
          return digits + 1;
        }
      }
    }
  }
  return 0;
}

function trimEndSpaces(text: string, start: number, end: number): number {
  let i = end;
  while (i > start && isSpaceOrTab(text.charCodeAt(i - 1))) i -= 1;
  return i;
}

/**
 * Count GFM table columns in a potential header row, or 0 if empty.
 * Strips at most one optional leading `|` and one optional trailing unescaped `|`.
 */
function countTableHeaderCols(text: string, start: number, end: number): number {
  const trimmedEnd = trimEndSpaces(text, start, end);
  if (start >= trimmedEnd) return 0;
  let from = start;
  let to = trimmedEnd;
  if (text.charCodeAt(from) === CH_PIPE) from += 1;
  if (to > from && text.charCodeAt(to - 1) === CH_PIPE) {
    let slashes = 0;
    for (let j = to - 2; j >= from && text.charCodeAt(j) === CH_BACKSLASH; j -= 1) slashes += 1;
    if (slashes % 2 === 0) to -= 1;
  }
  if (from >= to) {
    return trimmedEnd - start >= 2 && text.charCodeAt(start) === CH_PIPE && text.charCodeAt(trimmedEnd - 1) === CH_PIPE
      ? 1
      : 0;
  }
  let cols = 1;
  for (let i = from; i < to; i += 1) {
    const c = text.charCodeAt(i);
    if (c === CH_BACKSLASH && i + 1 < to) {
      i += 1;
      continue;
    }
    if (c === CH_PIPE) cols += 1;
  }
  return cols;
}

/**
 * Count columns in a GFM table delimiter row (`| --- | :---: |`), or 0 when not
 * a valid delimiter row. Matches remark-gfm: requires at least one `|` and every
 * cell must be `:?-+?:?` with optional surrounding spaces/tabs.
 */
function countTableDelimiterCols(text: string, start: number, end: number): number {
  if (start >= end) return 0;
  const first = text.charCodeAt(start);
  if (first !== CH_PIPE && first !== CH_DASH && first !== CH_COLON) return 0;

  const trimmedEnd = trimEndSpaces(text, start, end);
  if (start >= trimmedEnd) return 0;
  let hasPipe = false;
  for (let i = start; i < trimmedEnd; i += 1) {
    const c = text.charCodeAt(i);
    if (c === CH_PIPE) {
      hasPipe = true;
    } else if (c !== CH_DASH && c !== CH_COLON && c !== CH_SPACE && c !== CH_TAB) {
      return 0;
    }
  }
  if (!hasPipe) return 0;

  let from = start;
  let to = trimmedEnd;
  if (text.charCodeAt(from) === CH_PIPE) from += 1;
  if (to > from && text.charCodeAt(to - 1) === CH_PIPE) to -= 1;
  if (from >= to) return 0;

  let cols = 0;
  let i = from;
  for (;;) {
    let cellEnd = i;
    while (cellEnd < to && text.charCodeAt(cellEnd) !== CH_PIPE) cellEnd += 1;
    let p = i;
    while (p < cellEnd && isSpaceOrTab(text.charCodeAt(p))) p += 1;
    if (p < cellEnd && text.charCodeAt(p) === CH_COLON) p += 1;
    let dashes = 0;
    while (p < cellEnd && text.charCodeAt(p) === CH_DASH) {
      dashes += 1;
      p += 1;
    }
    if (dashes === 0) return 0;
    if (p < cellEnd && text.charCodeAt(p) === CH_COLON) p += 1;
    while (p < cellEnd && isSpaceOrTab(text.charCodeAt(p))) p += 1;
    if (p !== cellEnd) return 0;
    cols += 1;
    if (cellEnd === to) break;
    i = cellEnd + 1;
  }
  return cols;
}

/** Whether `[start, end)` begins with a Markdown link or footnote definition (`[label]:`). */
function isBracketDefinitionStart(text: string, start: number, end: number): boolean {
  if (start >= end || text.charCodeAt(start) !== CH_LBRACKET) return false;
  let i = start + 1;
  let nonSpace = false;
  while (i < end) {
    const c = text.charCodeAt(i);
    if (c === CH_BACKSLASH && i + 1 < end) {
      nonSpace = true;
      i += 2;
      continue;
    }
    if (c === CH_LBRACKET) return false;
    if (c === CH_RBRACKET) {
      return nonSpace && i + 1 < end && text.charCodeAt(i + 1) === CH_COLON;
    }
    if (c !== CH_SPACE && c !== CH_TAB) nonSpace = true;
    i += 1;
  }
  return false;
}

/**
 * Cheap linear pre-parse check for very large or deeply nested Markdown.
 * Returns the first exceeded bound, or null when the text is within bounds.
 */
export function exceededMarkdownBound(text: string): MarkdownBoundReason | null {
  const len = text.length;
  if (len > MARKDOWN_BOUNDS.maxChars) return 'chars';
  if (len === 0) return null;

  const hasCr = text.indexOf('\r') !== -1;

  let fenceChar = 0;
  let fenceLen = 0;
  let fenceBq = 0;
  let fenceBaseCol = 0;

  let prevLineBq = 0;
  // Parallel arrays avoid per-entry object allocation on the hot path.
  const listBq: number[] = [];
  const listCol: number[] = [];
  let totalContainers = 0;
  let canStartIndentedCode = true;
  // Code is skipped only while we are sure that it is code. What a tab before it means depends on columns that only the
  // parser knows. From the first such line on nothing is skipped any more: too much counted is plain text, too little is no bound.
  let sure = true;
  const stillSure = (from: number, to: number) => {
    for (let t = from; sure && t < to; t += 1) if (text.charCodeAt(t) === CH_TAB) sure = false;
    return sure;
  };

  let inTableCols = 0;
  let prevHeaderStart = -1;
  let prevHeaderEnd = -1;
  let tableCells = 0;

  let blockEmphasis = 0;
  let blockBracketDepth = 0;
  let blockLinkOpeners = 0;
  let blockMarks = 0;
  let totalBrackets = 0;
  let hasLinkDef = false;
  let footnoteRefs = 0;

  const resetBlock = (allowIndentedCode: boolean) => {
    inTableCols = 0;
    prevHeaderStart = -1;
    prevHeaderEnd = -1;
    blockEmphasis = 0;
    blockBracketDepth = 0;
    blockLinkOpeners = 0;
    blockMarks = 0;
    canStartIndentedCode = allowIndentedCode;
  };

  let pos = 0;
  while (pos < len) {
    let lineEnd: number;
    let nextPos: number;
    if (!hasCr) {
      const nl = text.indexOf('\n', pos);
      if (nl === -1) {
        lineEnd = len;
        nextPos = len;
      } else {
        lineEnd = nl;
        nextPos = nl + 1;
      }
    } else {
      lineEnd = pos;
      while (lineEnd < len) {
        const c = text.charCodeAt(lineEnd);
        if (c === CH_LF || c === CH_CR) break;
        lineEnd += 1;
      }
      nextPos =
        lineEnd < len
          ? lineEnd + (text.charCodeAt(lineEnd) === CH_CR && text.charCodeAt(lineEnd + 1) === CH_LF ? 2 : 1)
          : len;
    }
    const hasLineBreak = lineEnd < len;

    // 1. Inside a fenced code block: skip contents until a matching closing fence
    // within the container's indentation limit, or until an enclosing container ends.
    if (fenceChar !== 0) {
      let i = pos;
      let matchedBq = 0;
      let afterBqCol = 0;
      while (matchedBq < fenceBq) {
        let col = afterBqCol;
        while (i < lineEnd) {
          const c = text.charCodeAt(i);
          if (c === CH_SPACE) col += 1;
          else if (c === CH_TAB) col += 4 - (col % 4);
          else break;
          i += 1;
        }
        if (i < lineEnd && col - afterBqCol < 4 && text.charCodeAt(i) === CH_GT) {
          matchedBq += 1;
          i += 1;
          afterBqCol = 0;
          if (i < lineEnd) {
            const afterGt = text.charCodeAt(i);
            if (afterGt === CH_SPACE) {
              i += 1;
            } else if (afterGt === CH_TAB) {
              afterBqCol = 3;
              i += 1;
            }
          }
        } else {
          break;
        }
      }
      if (matchedBq === fenceBq) {
        let closeCol = afterBqCol;
        while (i < lineEnd) {
          const c = text.charCodeAt(i);
          if (c === CH_SPACE) closeCol += 1;
          else if (c === CH_TAB) closeCol += 4 - (closeCol % 4);
          else break;
          i += 1;
        }
        if (i < lineEnd && fenceBaseCol > 0 && closeCol < fenceBaseCol) {
          // Non-blank line dedented past enclosing list item: closes fence and re-scans line.
          fenceChar = 0;
          fenceLen = 0;
          fenceBq = 0;
          fenceBaseCol = 0;
        } else {
          if (
            closeCol - fenceBaseCol < 4 &&
            isClosingFence(text, i, lineEnd, fenceChar, fenceLen) &&
            hasLineBreak
          ) {
            fenceChar = 0;
            fenceLen = 0;
            fenceBq = 0;
            fenceBaseCol = 0;
            canStartIndentedCode = true;
          }
          pos = nextPos;
          continue;
        }
      } else {
        fenceChar = 0;
        fenceLen = 0;
        fenceBq = 0;
        fenceBaseCol = 0;
      }
    }

    // 2. Count leading blockquote markers (`>`).
    let i = pos;
    let lineBq = 0;
    let col = 0;
    for (;;) {
      let spIdx = i;
      let spCol = col;
      while (spIdx < lineEnd) {
        const c = text.charCodeAt(spIdx);
        if (c === CH_SPACE) spCol += 1;
        else if (c === CH_TAB) spCol += 4 - (spCol % 4);
        else break;
        spIdx += 1;
      }
      if (spIdx < lineEnd && spCol - col < 4 && text.charCodeAt(spIdx) === CH_GT) {
        lineBq += 1;
        if (lineBq > MARKDOWN_BOUNDS.maxBlockDepth) return 'block-depth';
        i = spIdx + 1;
        col = 0;
        if (i < lineEnd) {
          const afterGt = text.charCodeAt(i);
          if (afterGt === CH_SPACE) {
            i += 1;
          } else if (afterGt === CH_TAB) {
            col = 3;
            i += 1;
          }
        }
      } else {
        i = spIdx;
        col = spCol;
        break;
      }
    }

    while (listBq.length > 0 && listBq[listBq.length - 1] > lineBq) {
      listBq.pop();
      listCol.pop();
    }
    if (lineBq !== prevLineBq) {
      resetBlock(true);
    }
    prevLineBq = lineBq;

    // 3. Blank lines reset block state.
    if (i === lineEnd) {
      if (lineBq > 0) {
        totalContainers += lineBq;
        if (totalContainers > MARKDOWN_BOUNDS.maxBlockContainers) return 'block-containers';
      }
      resetBlock(true);
      pos = nextPos;
      continue;
    }

    const indent = col;
    while (
      listBq.length > 0 &&
      listBq[listBq.length - 1] === lineBq &&
      indent < listCol[listCol.length - 1]
    ) {
      listBq.pop();
      listCol.pop();
    }

    const baseCol =
      listBq.length > 0 && listBq[listBq.length - 1] === lineBq
        ? listCol[listCol.length - 1]
        : 0;

    // 4. Indented code block (4+ spaces past current container content column).
    if (canStartIndentedCode && indent >= baseCol + 4 && stillSure(pos, i)) {
      totalContainers += lineBq;
      if (totalContainers > MARKDOWN_BOUNDS.maxBlockContainers) return 'block-containers';
      resetBlock(true);
      pos = nextPos;
      continue;
    }

    // 5. Scan inline list markers and nested blockquotes on this line.
    let markerCol = indent;
    let baseForMarker = baseCol;
    let lineListMarkers = 0;
    let inlineBq = 0;
    let thematic = false;

    for (;;) {
      if (markerCol - baseForMarker >= 4) break;
      const head = text.charCodeAt(i);
      if (
        lineListMarkers === 0 &&
        inlineBq === 0 &&
        (head === CH_DASH || head === CH_STAR || head === CH_UNDERSCORE) &&
        isThematicBreak(text, i, lineEnd)
      ) {
        thematic = true;
        break;
      }
      if (head === CH_GT) {
        inlineBq += 1;
        if (lineBq + listBq.length + inlineBq > MARKDOWN_BOUNDS.maxBlockDepth) {
          return 'block-depth';
        }
        i += 1;
        let nextCol = 0;
        if (i < lineEnd) {
          const afterGt = text.charCodeAt(i);
          if (afterGt === CH_SPACE) {
            i += 1;
          } else if (afterGt === CH_TAB) {
            i += 1;
            nextCol = 3;
          }
        }
        while (i < lineEnd) {
          const c = text.charCodeAt(i);
          if (c === CH_SPACE) nextCol += 1;
          else if (c === CH_TAB) nextCol += 4 - (nextCol % 4);
          else break;
          i += 1;
        }
        markerCol = nextCol;
        baseForMarker = 0;
        if (i === lineEnd) break;
        continue;
      }
      const markerWidth = matchListMarkerWidth(text, i, lineEnd, hasLineBreak);
      if (markerWidth === 0) break;
      lineListMarkers += 1;
      const afterMarkerCol = markerCol + markerWidth;
      let spIdx = i + markerWidth;
      let spCol = afterMarkerCol;
      while (spIdx < lineEnd) {
        const c = text.charCodeAt(spIdx);
        if (c === CH_SPACE) spCol += 1;
        else if (c === CH_TAB) spCol += 4 - (spCol % 4);
        else break;
        spIdx += 1;
      }
      const spacesAfter = spCol - afterMarkerCol;
      const contentCol =
        spIdx === lineEnd || spacesAfter > 4
          ? afterMarkerCol + 1
          : afterMarkerCol + Math.max(1, spacesAfter);
      listBq.push(lineBq + inlineBq);
      listCol.push(contentCol);
      if (lineBq + inlineBq + listBq.length > MARKDOWN_BOUNDS.maxBlockDepth) {
        return 'block-depth';
      }
      i = spIdx;
      markerCol = spCol;
      baseForMarker = contentCol;
      if (i === lineEnd) break;
    }

    totalContainers += lineBq + inlineBq + lineListMarkers;
    if (totalContainers > MARKDOWN_BOUNDS.maxBlockContainers) return 'block-containers';

    if (lineListMarkers > 0 || inlineBq > 0) {
      resetBlock(true);
    }

    if (thematic) {
      resetBlock(true);
      pos = nextPos;
      continue;
    }

    if (i === lineEnd) {
      canStartIndentedCode = true;
      pos = nextPos;
      continue;
    }

    // Indented code block beginning on the first line of a list item or inner blockquote.
    if ((lineListMarkers > 0 || inlineBq > 0) && markerCol - baseForMarker >= 4 && stillSure(pos, i)) {
      resetBlock(true);
      pos = nextPos;
      continue;
    }

    // 6. Opening fenced code block (` ``` ` or `~~~`).
    if (markerCol - baseForMarker < 4) {
      const fLen = matchOpeningFenceLen(text, i, lineEnd);
      if (fLen > 0 && stillSure(pos, i)) {
        fenceChar = text.charCodeAt(i);
        fenceLen = fLen;
        fenceBq = lineBq + inlineBq;
        fenceBaseCol = baseForMarker;
        resetBlock(false);
        pos = nextPos;
        continue;
      }
    }

    // 7. ATX heading interrupts tables and begins a fresh inline block.
    const heading = markerCol - baseForMarker < 4 && isAtxHeading(text, i, lineEnd, hasLineBreak);
    if (heading) {
      resetBlock(true);
    } else if (inTableCols > 0) {
      tableCells += inTableCols;
      if (tableCells > MARKDOWN_BOUNDS.maxTableCells) return 'table-cells';
      blockEmphasis = 0;
      blockBracketDepth = 0;
      blockLinkOpeners = 0;
      blockMarks = 0;
      prevHeaderStart = -1;
      prevHeaderEnd = -1;
      canStartIndentedCode = false;
    } else {
      let startedTable = false;
      if (prevHeaderStart !== -1 && markerCol - baseForMarker < 4) {
        const delimCols = countTableDelimiterCols(text, i, lineEnd);
        if (
          delimCols > 0 &&
          (hasLineBreak || delimCols > MARKDOWN_BOUNDS.maxTableCells) &&
          delimCols === countTableHeaderCols(text, prevHeaderStart, prevHeaderEnd)
        ) {
          inTableCols = delimCols;
          tableCells += inTableCols;
          if (tableCells > MARKDOWN_BOUNDS.maxTableCells) return 'table-cells';
          prevHeaderStart = -1;
          prevHeaderEnd = -1;
          blockEmphasis = 0;
          blockBracketDepth = 0;
          blockLinkOpeners = 0;
          blockMarks = 0;
          canStartIndentedCode = false;
          startedTable = true;
        }
      }
      if (startedTable) {
        pos = nextPos;
        continue;
      }
      if (markerCol - baseForMarker < 4) {
        prevHeaderStart = i;
        prevHeaderEnd = lineEnd;
        if (text.charCodeAt(i) === CH_LBRACKET && isBracketDefinitionStart(text, i, lineEnd)) {
          hasLinkDef = true;
          if (totalBrackets > MARKDOWN_BOUNDS.maxLinkedBrackets) return 'linked-brackets';
        }
      } else {
        prevHeaderStart = -1;
        prevHeaderEnd = -1;
      }
      canStartIndentedCode = false;
    }

    // 8. Inline scan for emphasis/strikethrough delimiters, brackets, links, and footnotes.
    // Matched inline backtick code spans are skipped so literal code does not count as
    // Markdown nesting; backtick runs on a line are indexed once on demand to stay O(n).
    let tickRunsByLen: Map<number, number[]> | null = null;
    let tickRunPos: Map<number, number> | null = null;
    for (let k = i; k < lineEnd; k += 1) {
      const ch = text.charCodeAt(k);
      // A run of dashes is one, like the runs below.
      if (MARKS.has(ch) && (ch !== CH_DASH || text.charCodeAt(k - 1) !== CH_DASH) && (blockMarks += 1) > MARKDOWN_BOUNDS.maxMarksPerBlock) return 'marks';
      if (ch === CH_BACKSLASH) {
        if (k + 1 < lineEnd) k += 1;
        continue;
      }
      if (ch === CH_BACKTICK) {
        if (tickRunsByLen === null) {
          tickRunsByLen = new Map();
          tickRunPos = new Map();
          let scan = k;
          while (scan < lineEnd) {
            if (text.charCodeAt(scan) === CH_BACKTICK) {
              const runStart = scan;
              while (scan + 1 < lineEnd && text.charCodeAt(scan + 1) === CH_BACKTICK) scan += 1;
              const runLen = scan - runStart + 1;
              let list = tickRunsByLen.get(runLen);
              if (!list) {
                list = [];
                tickRunsByLen.set(runLen, list);
              }
              list.push(runStart, scan);
            }
            scan += 1;
          }
        }
        const tickStart = k;
        while (k + 1 < lineEnd && text.charCodeAt(k + 1) === CH_BACKTICK) k += 1;
        const tickLen = k - tickStart + 1;
        const runs = tickRunsByLen.get(tickLen);
        if (runs) {
          let cursor = tickRunPos!.get(tickLen) ?? 0;
          while (cursor < runs.length && runs[cursor] <= k) cursor += 2;
          if (cursor < runs.length) {
            k = runs[cursor + 1];
            tickRunPos!.set(tickLen, cursor + 2);
          } else {
            tickRunPos!.set(tickLen, cursor);
          }
        }
        continue;
      }
      if (ch === CH_STAR || ch === CH_UNDERSCORE || ch === CH_TILDE) {
        const runStart = k;
        while (k + 1 < lineEnd && text.charCodeAt(k + 1) === ch) k += 1;
        const runLen = k - runStart + 1;
        const prev = runStart > i ? text.charCodeAt(runStart - 1) : CH_SPACE;
        const next = k + 1 < lineEnd ? text.charCodeAt(k + 1) : CH_SPACE;
        if (isWhitespaceCode(prev) && isWhitespaceCode(next)) continue;
        if (
          ch === CH_UNDERSCORE &&
          isAsciiAlnum(prev) &&
          (isAsciiAlnum(next) || (k + 1 === len && !hasLineBreak))
        ) {
          continue;
        }
        const units = (runLen + 1) >> 1;
        blockEmphasis += units;
        if (blockEmphasis > MARKDOWN_BOUNDS.maxEmphasisUnitsPerBlock) return 'emphasis';
        continue;
      }
      if (ch === CH_LBRACKET) {
        totalBrackets += 1;
        if (hasLinkDef && totalBrackets > MARKDOWN_BOUNDS.maxLinkedBrackets) {
          return 'linked-brackets';
        }
        blockBracketDepth += 1;
        if (blockBracketDepth > MARKDOWN_BOUNDS.maxBracketDepth) return 'bracket-depth';
        if (k + 1 < lineEnd && text.charCodeAt(k + 1) === CH_CARET) {
          footnoteRefs += 1;
          if (footnoteRefs > MARKDOWN_BOUNDS.maxFootnoteRefs) return 'footnotes';
        }
        continue;
      }
      if (ch === CH_RBRACKET) {
        if (blockBracketDepth > 0) blockBracketDepth -= 1;
        if (k + 1 < lineEnd) {
          const after = text.charCodeAt(k + 1);
          if (after === CH_LPAREN || after === CH_LBRACKET) {
            blockLinkOpeners += 1;
            if (blockLinkOpeners > MARKDOWN_BOUNDS.maxLinkOpenersPerBlock) {
              return 'link-openers';
            }
          }
        }
      }
    }

    pos = nextPos;
  }

  return null;
}

/**
 * Whether Markdown text exceeds the rendering bounds and should be shown as plain text.
 */
export function shouldShowPlainMarkdown(text: string): boolean {
  return exceededMarkdownBound(text) !== null;
}
