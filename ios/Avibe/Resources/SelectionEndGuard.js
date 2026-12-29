(() => {
  "use strict";

  const BUBBLE_SELECTOR = "[data-message-bubble], [data-own-bubble]";
  const BLOCK_TAGS = new Set([
    "ADDRESS", "BLOCKQUOTE", "DD", "DIV", "DT",
    "H1", "H2", "H3", "H4", "H5", "H6",
    "LI", "P", "PRE", "TD", "TH", "TR",
  ]);
  const CROSS_BLOCK_TAGS = new Set(["P", "LI", "H1", "H2", "H3", "H4", "H5", "H6", "BLOCKQUOTE"]);
  const NO_CROSS_TAGS = new Set(["TABLE", "THEAD", "TBODY", "TFOOT", "TR", "TD", "TH", "PRE", "CODE"]);
  const WALK_STOP_TAGS = new Set([
    "BR", "IMG", "SVG", "VIDEO", "CANVAS", "IFRAME", "AUDIO", "OBJECT", "EMBED", "HR",
  ]);
  const HANDLE_LIFT_EVENT = "avibe:native:selection.lift";
  const isWalkStopElement = (node) =>
    Boolean(node && node.nodeType === 1 && node.tagName && WALK_STOP_TAGS.has(String(node.tagName).toUpperCase()));
  const SPACE_RE = /\s/;
  const PUNCT_RE = /\p{P}/u;
  const CJK_RE = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/u;
  const FULLWIDTH_PUNCT_RE =
    /[\u3000-\u303F\uFE10-\uFE1F\uFE30-\uFE4F\uFE50-\uFE6F\uFF01-\uFF0F\uFF1A-\uFF20\uFF3B-\uFF40\uFF5B-\uFF65]/u;
  const graphemeSeg =
    typeof Intl !== "undefined" && typeof Intl.Segmenter === "function"
      ? new Intl.Segmenter(undefined, { granularity: "grapheme" })
      : null;
  const wordSeg =
    typeof Intl !== "undefined" && typeof Intl.Segmenter === "function"
      ? new Intl.Segmenter(undefined, { granularity: "word" })
      : null;
  const isOneWord = (text) => (wordSeg ? Array.from(wordSeg.segment(text)).length === 1 : false);

  // Measured on iOS 27.2 WebKit across 5 axes (start top/mid/bot, 14/17/20 px,
  // straight vs right-then-down, downward vs upward, top vs bottom of screen;
  // n=33 sweeps, Guard OFF):
  // - Downward/forward coarse drag probes ~38 pt above fingerY (flips lines at
  //   seam + 36.2..38.6 pt; reaches end-of-message at lastLine.bottom + 39.8..40.9 pt).
  // - Upward/backward coarse drag is NOT shifted 38 pt above; it flips lines at
  //   seam - 3.2..5.4 pt (~4.5 pt below fingerY) and reaches offset 0 at
  //   firstLine.top - 4.4..5.1 pt.
  const DOWNWARD_PROBE_OFFSET_PT = 38;
  const UPWARD_PROBE_OFFSET_PT = 4.5;

  const isSpace = (ch) => Boolean(ch) && SPACE_RE.test(ch);
  const isPunct = (ch) => Boolean(ch) && PUNCT_RE.test(ch);
  const isCJK = (ch) => Boolean(ch) && CJK_RE.test(ch);
  const isFullWidthPunct = (ch) => Boolean(ch) && PUNCT_RE.test(ch) && FULLWIDTH_PUNCT_RE.test(ch);

  function isProtectedPunctuationBoundary(leftChar, rightChar, side) {
    const left = leftChar || "";
    const right = rightChar || "";
    if (!left && !right) return false;
    const inside = side === "start" ? right : left;
    if (isSpace(inside)) return false;
    if (!isPunct(left) && !isPunct(right)) return false;
    return isFullWidthPunct(left) || isFullWidthPunct(right) || isCJK(left) || isCJK(right);
  }

  function graphemeTokens(text) {
    if (!text) return [];
    const tokens = [];
    if (graphemeSeg) {
      for (const s of graphemeSeg.segment(text)) {
        tokens.push({ text: s.segment, start: s.index, end: s.index + s.segment.length });
      }
      return tokens;
    }
    let idx = 0;
    for (const ch of text) {
      tokens.push({ text: ch, start: idx, end: idx + ch.length });
      idx += ch.length;
    }
    return tokens;
  }

  function classifyTouchGesture({ hadSelectionOnTouchDown, nearHandleOnTouchDown, selectionAppearedDuringTouch }) {
    if (hadSelectionOnTouchDown && nearHandleOnTouchDown) return "handle_drag";
    if (selectionAppearedDuringTouch) return "coarse_long_press";
    return "other";
  }

  function sameVisualLine(a, b) {
    if (!a || !b) return false;
    return Math.abs(a.top - b.top) <= Math.max(a.height, b.height, 8) * 0.5;
  }

  /**
   * "Finger is at the mark" geometric rule (using WebKit's measured vertical
   * probe offsets: DOWNWARD_PROBE_OFFSET_PT above fingerY when extending
   * forwards/downwards, UPWARD_PROBE_OFFSET_PT below fingerY when extending
   * backwards/upwards):
   * 1. wordRect and edgeRect share a visual line; same-line RTL is skipped.
   * 2. x: within 1 mark width on the mark's outer side, and not past wordRect's
   *    midpoint when mark and word share a line.
   * 3. y / wrapped / single-border:
   *    - side === "end", same line: !crossedBorder and fingerY in [markRect.top - tol, markRect.bottom + 36].
   *    - side === "end", later line (wordRect.top > markRect.top):
   *      - If more text follows on word's line, wordText is one word, and fingerX > edgeRect.right + charW,
   *        take the mark at any height (fingerY >= markRect.top - tol).
   *      - Across a border (crossedBorder), always require farRight and no extra text on word's line when
   *        falling back to the seam limit; on a plain wrap, keep the seam limit beside the new rule.
   *    - side === "start": !crossedBorder, probeY = fingerY + UPWARD_PROBE_OFFSET_PT >= markRect.top and
   *      fingerY <= markRect.bottom + tol.
   */
  function shouldTakeCandidateByRects({
    side, markRect, wordRect, edgeRect, fingerX, fingerY,
    hasMoreOnWordLine = false, crossedBorder = false, oneWord = true,
  }) {
    if (!markRect || !wordRect || !edgeRect) return false;
    if (typeof fingerX !== "number" || !Number.isFinite(fingerX)) return false;
    if (typeof fingerY !== "number" || !Number.isFinite(fingerY)) return false;
    if (!sameVisualLine(wordRect, edgeRect)) return false;

    const sameLine = sameVisualLine(markRect, wordRect);
    const markW = Math.max(markRect.width, 8);
    const wordMidX = (wordRect.left + wordRect.right) * 0.5;
    const tol = Math.max(markRect.height, 14) * 0.5;

    if (side === "end") {
      if (sameLine) {
        if (crossedBorder) return false;
        if (markRect.left >= wordRect.right) return false; // RTL
        if (fingerX < markRect.left - markW || fingerX > wordMidX) return false;
        if (fingerY < markRect.top - tol) return false;
        return fingerY <= markRect.bottom + (DOWNWARD_PROBE_OFFSET_PT - 2);
      }
      if (wordRect.top <= markRect.top) return false;
      if (fingerX < markRect.left - markW) return false;
      if (fingerY < markRect.top - tol) return false;
      const farRight = fingerX > edgeRect.right + Math.max(edgeRect.width, wordRect.width, 8);
      if (hasMoreOnWordLine && oneWord && farRight) return true;
      if (crossedBorder && (hasMoreOnWordLine || !farRight)) return false;
      const seamY = (markRect.bottom + wordRect.top) * 0.5;
      return fingerY <= seamY + (DOWNWARD_PROBE_OFFSET_PT - 2);
    }

    if (side === "start") {
      if (crossedBorder) return false;
      if (sameLine && markRect.right <= wordRect.left) return false; // RTL
      if (fingerX > markRect.right + markW) return false;
      if (sameLine && fingerX < wordMidX) return false;
      const probeY = fingerY + UPWARD_PROBE_OFFSET_PT;
      return probeY >= markRect.top && fingerY <= markRect.bottom + tol;
    }

    return false;
  }

  function isPointNearSelectionHandle(sel, x, y, pad = 44) {
    if (!sel || sel.rangeCount === 0 || sel.isCollapsed) return false;
    const rects = Array.from(sel.getRangeAt(0).getClientRects()).filter((r) => r.width > 0 || r.height > 0);
    if (rects.length === 0) return false;
    const first = rects[0];
    const last = rects[rects.length - 1];
    const firstMidY = (first.top + first.bottom) * 0.5;
    const lastMidY = (last.top + last.bottom) * 0.5;
    const near = (hx, hy) => Math.abs(x - hx) <= pad && Math.abs(y - hy) <= pad;
    return (
      near(first.left, first.top - 6) || near(first.left, firstMidY) ||
      near(first.right, first.top - 6) || near(first.right, firstMidY) ||
      near(last.right, last.bottom + 6) || near(last.right, lastMidY) ||
      near(last.left, last.bottom + 6) || near(last.left, lastMidY)
    );
  }

  function bubbleOf(node) {
    if (!node) return null;
    const el = node.nodeType === 1 ? node : node.parentElement;
    return el && typeof el.closest === "function" ? el.closest(BUBBLE_SELECTOR) : null;
  }

  function blockOf(node, bubble) {
    let el = node && node.nodeType === 1 ? node : node && node.parentElement;
    while (el && el !== bubble) {
      if (BLOCK_TAGS.has(el.tagName)) return el;
      el = el.parentElement;
    }
    return bubble;
  }

  function isEditableNode(node) {
    let el = node && node.nodeType === 1 ? node : node && node.parentElement;
    while (el) {
      if (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SELECT" || el.isContentEditable) {
        return true;
      }
      el = el.parentElement;
    }
    return false;
  }

  const sameEndpoint = (aNode, aOff, bNode, bOff) => aNode === bNode && aOff === bOff;

  function freshCharRect(node, start, end) {
    const r = document.createRange();
    r.setStart(node, start);
    r.setEnd(node, end);
    const rect = r.getBoundingClientRect();
    return rect && (rect.width > 0 || rect.height > 0) ? rect : null;
  }

  function hasForbiddenCrossAncestor(node, bubble) {
    for (let el = node && node.nodeType === 1 ? node : node && node.parentElement; el && el !== bubble; el = el.parentElement) {
      if (NO_CROSS_TAGS.has(String(el.tagName || "").toUpperCase())) return true;
    }
    return false;
  }

  function nextTextNode(bubble, block, node, dir, allowCross) {
    if (!bubble || !node || typeof document.createTreeWalker !== "function") return null;
    const walker = document.createTreeWalker(bubble, typeof NodeFilter !== "undefined" ? NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT : 5);
    walker.currentNode = node;
    let crossed = false;
    for (let cur; (cur = dir < 0 ? walker.previousNode() : walker.nextNode()); ) {
      if (cur.nodeType === 1) {
        const tag = String(cur.tagName || "").toUpperCase();
        if (tag === "CODE" && !crossed) { allowCross = false; continue; }
        if (NO_CROSS_TAGS.has(tag)) return null;
        if (tag === "BR") { if (!allowCross || crossed) return null; crossed = true; continue; }
        if (isWalkStopElement(cur)) return null;
        continue;
      }
      if (!cur.data) continue;
      const curBlock = blockOf(cur, bubble);
      if (curBlock !== block) {
        if (!allowCross || crossed) return null;
        if (!cur.data.trim()) continue;
        if (curBlock === bubble || block === bubble ||
            !CROSS_BLOCK_TAGS.has(String(block.tagName || "").toUpperCase()) ||
            !CROSS_BLOCK_TAGS.has(String(curBlock.tagName || "").toUpperCase()) ||
            hasForbiddenCrossAncestor(cur, bubble)) return null;
        return { node: cur, crossed: true };
      }
      // react-markdown writes a hard break as <br> followed by its own "\n" text node.
      if (allowCross && !crossed && cur.data === "\n" && cur.previousSibling && String(cur.previousSibling.tagName || "").toUpperCase() === "BR") continue;
      if (crossed && !cur.data.trim()) continue;
      if (crossed && hasForbiddenCrossAncestor(cur, bubble)) return null;
      return { node: cur, crossed };
    }
    return null;
  }

  function hasMoreTextOnSameLine(bubble, block, edgeNode, edgeOffset, edgeRect) {
    let node = edgeNode, tokens = graphemeTokens(node.data || "");
    let idx = tokens.findIndex((t) => t.start >= edgeOffset);
    if (idx < 0) idx = tokens.length;
    while (true) {
      while (idx >= tokens.length) {
        const step = nextTextNode(bubble, block, node, 1, false);
        if (!step) return false;
        node = step.node; tokens = graphemeTokens(node.data || ""); idx = 0;
      }
      const tok = tokens[idx++];
      if (tok.text === "\n") return false;
      if (isSpace(tok.text)) continue;
      return sameVisualLine(edgeRect, freshCharRect(node, tok.start, tok.end));
    }
  }

  function resolveTextEndpoint(bubble, node, offset, side) {
    if (!node) return null;
    if (node.nodeType === 3) return { node, offset };
    if (node.nodeType !== 1 || !node.childNodes) return null;
    const children = node.childNodes;
    const dir = side === "end" ? -1 : 1;
    for (let i = dir < 0 ? Math.min(offset, children.length) - 1 : Math.max(0, offset); i >= 0 && i < children.length; i += dir) {
      let cur = children[i];
      if (!cur || isWalkStopElement(cur)) return null;
      while (cur && cur.nodeType === 1 && cur.childNodes && cur.childNodes.length) {
        if (isWalkStopElement(cur) || BLOCK_TAGS.has(cur.tagName)) return null;
        cur = dir < 0 ? cur.childNodes[cur.childNodes.length - 1] : cur.childNodes[0];
      }
      if (!cur || isWalkStopElement(cur)) return null;
      if (cur && cur.nodeType === 3 && cur.data && cur.data.length > 0 && bubbleOf(cur) === bubble) {
        return { node: cur, offset: dir < 0 ? cur.data.length : 0 };
      }
    }
    return null;
  }

  function findCandidateFromSystemEdge(bubble, edgeNode, edgeOffset, stopNode, stopOffset, side) {
    const resolved = resolveTextEndpoint(bubble, edgeNode, edgeOffset, side);
    if (!resolved) return null;
    const block = blockOf(resolved.node, bubble);
    const dir = side === "end" ? -1 : 1;
    let node = resolved.node;
    let tokens = graphemeTokens(node.data || "");
    let idx = dir < 0 ? -1 : tokens.length;
    if (dir < 0) {
      for (let i = tokens.length - 1; i >= 0; i--) {
        if (tokens[i].end <= resolved.offset) { idx = i; break; }
      }
    } else {
      for (let i = 0; i < tokens.length; i++) {
        if (tokens[i].start >= resolved.offset) { idx = i; break; }
      }
    }

    let edgeToken = null;
    let wordToken = null;
    const walked = [];
    let crossedBorder = false;
    let pendingSpaces = false;
    const canCross = side === "end" && !hasForbiddenCrossAncestor(resolved.node, bubble);

    while (true) {
      while (idx < 0 || idx >= tokens.length) {
        const step = nextTextNode(bubble, block, node, dir, canCross && walked.length > 0 && !crossedBorder);
        if (!step) return null;
        if (step.crossed) { crossedBorder = true; pendingSpaces = true; }
        node = step.node;
        tokens = graphemeTokens(node.data || "");
        idx = dir < 0 ? tokens.length - 1 : 0;
      }
      const tok = tokens[idx];
      if (node === stopNode && ((dir < 0 && tok.start < stopOffset) || (dir > 0 && tok.end > stopOffset))) {
        return null;
      }
      const ch = tok.text;
      if (ch === "\n") {
        if (!canCross || walked.length === 0 || crossedBorder) return null;
        crossedBorder = true; pendingSpaces = true; idx += dir; continue;
      }
      if (isSpace(ch)) {
        if (!canCross || walked.length === 0) return null;
        pendingSpaces = true; idx += dir; continue;
      }
      if (pendingSpaces && !crossedBorder) return null;
      if (isPunct(ch)) {
        if (walked.length === 0 || !wordToken || !edgeToken) return null;
        const leftChar = side === "end" ? ch : wordToken.text;
        const rightChar = side === "end" ? wordToken.text : ch;
        if (!isProtectedPunctuationBoundary(leftChar, rightChar, side)) return null;
        const wordText = dir < 0 ? walked.reverse().join("") : walked.join("");
        return {
          candidateNode: node,
          candidateOffset: side === "end" ? tok.end : tok.start,
          markToken: { node, start: tok.start, end: tok.end, text: ch },
          wordToken,
          edgeToken,
          edgeNode: resolved.node,
          edgeOffset: resolved.offset,
          edgeBlock: block,
          crossedBorder,
          wordText,
        };
      }
      if (crossedBorder) return null;
      const wrapped = { node, start: tok.start, end: tok.end, text: ch };
      if (!edgeToken) edgeToken = wrapped;
      wordToken = wrapped;
      walked.push(ch);
      idx += dir;
    }
  }

  function createCoarseSelectionGuard(options = {}) {
    const nowFn = options.nowFn || (() => (typeof performance !== "undefined" ? performance.timeOrigin + performance.now() : Date.now()));
    const setTimer = options.setTimer || ((fn, ms) => setTimeout(fn, ms));
    const clearTimer = options.clearTimer || ((id) => clearTimeout(id));
    const onRequestFollow = options.onRequestFollow || (() => {});
    const postLiftMs = typeof options.postLiftMs === "number" ? options.postLiftMs : 35;

    let touchSeq = 0;
    let followRequestedSeq = 0;
    let touchCancelTimer = null;

    let touchDown = false;
    let multiTouch = false;
    let hadSelectionOnDown = false;
    let nearHandleOnDown = false;
    let selectionAppeared = false;
    let handleDragging = false;
    let gestureClass = "other";

    let pageDown = null; // { x, y }
    let coordOffset = null; // { dx, dy }
    let initialAnchor = null;
    let downRange = null;
    let activeSide = null;
    let lastFinger = null; // { x, y } in page coordinates
    let systemRange = null;
    let ownWriteTarget = null;
    let postLiftPending = null; // { x, y, anchor, side, timerId }

    function clearTouchCancelTimer() {
      if (touchCancelTimer !== null) {
        clearTimer(touchCancelTimer);
        touchCancelTimer = null;
      }
    }

    function clearPostLift() {
      if (postLiftPending && postLiftPending.timerId !== null) clearTimer(postLiftPending.timerId);
      postLiftPending = null;
    }

    function clearDragState() {
      clearTouchCancelTimer();
      touchDown = false;
      pageDown = null;
      coordOffset = null;
      initialAnchor = null;
      downRange = null;
      activeSide = null;
      lastFinger = null;
      systemRange = null;
      followRequestedSeq = 0;
      handleDragging = false;
      gestureClass = "other";
    }

    function readBubbleRange(sel) {
      if (!sel || sel.rangeCount === 0 || sel.isCollapsed) return null;
      const r = sel.getRangeAt(0);
      if (isEditableNode(r.startContainer) || isEditableNode(r.endContainer)) return null;
      const startBubble = bubbleOf(r.startContainer);
      if (!startBubble || bubbleOf(r.endContainer) !== startBubble) return null;
      return {
        startNode: r.startContainer,
        startOffset: r.startOffset,
        endNode: r.endContainer,
        endOffset: r.endOffset,
        bubble: startBubble,
      };
    }

    function determineSide(cur, anchor, fallback) {
      const startSame = sameEndpoint(cur.startNode, cur.startOffset, anchor.startNode, anchor.startOffset);
      const endSame = sameEndpoint(cur.endNode, cur.endOffset, anchor.endNode, anchor.endOffset);
      if (startSame && !endSame) return "end";
      if (endSame && !startSame) return "start";
      return startSame && endSame ? fallback : null;
    }

    function computeOverride(cur, anchor, side, fingerX, fingerY) {
      if (!cur || !anchor || !side || cur.bubble !== anchor.bubble) return null;
      const edgeNode = side === "end" ? cur.endNode : cur.startNode;
      const edgeOffset = side === "end" ? cur.endOffset : cur.startOffset;
      const stopNode = side === "end" ? anchor.endNode : anchor.startNode;
      const stopOffset = side === "end" ? anchor.endOffset : anchor.startOffset;
      const cand = findCandidateFromSystemEdge(cur.bubble, edgeNode, edgeOffset, stopNode, stopOffset, side);
      if (!cand) return null;

      const markRect = freshCharRect(cand.markToken.node, cand.markToken.start, cand.markToken.end);
      const wordRect = freshCharRect(cand.wordToken.node, cand.wordToken.start, cand.wordToken.end);
      const edgeRect = freshCharRect(cand.edgeToken.node, cand.edgeToken.start, cand.edgeToken.end);
      const hasMoreOnWordLine =
        side === "end" && markRect && wordRect && edgeRect && !sameVisualLine(markRect, wordRect)
          ? hasMoreTextOnSameLine(cur.bubble, cand.edgeBlock, cand.edgeNode, cand.edgeOffset, edgeRect)
          : false;
      if (!shouldTakeCandidateByRects({
        side, markRect, wordRect, edgeRect, fingerX, fingerY,
        hasMoreOnWordLine, crossedBorder: cand.crossedBorder, oneWord: isOneWord(cand.wordText),
      })) {
        return null;
      }
      return side === "end"
        ? { side, startNode: anchor.startNode, startOffset: anchor.startOffset, endNode: cand.candidateNode, endOffset: cand.candidateOffset }
        : { side, startNode: cand.candidateNode, startOffset: cand.candidateOffset, endNode: anchor.endNode, endOffset: anchor.endOffset };
    }

    function applyRange(sel, target) {
      // Preserve WebKit's selection direction: backwards drags keep base at end, extent at start.
      if (target.side === "start") {
        sel.setBaseAndExtent(target.endNode, target.endOffset, target.startNode, target.startOffset);
      } else {
        sel.setBaseAndExtent(target.startNode, target.startOffset, target.endNode, target.endOffset);
      }
      ownWriteTarget = {
        startNode: target.startNode,
        startOffset: target.startOffset,
        endNode: target.endNode,
        endOffset: target.endOffset,
        untilMs: nowFn() + 140,
      };
    }

    function isOwnRange(cur) {
      return (
        Boolean(ownWriteTarget) &&
        sameEndpoint(cur.startNode, cur.startOffset, ownWriteTarget.startNode, ownWriteTarget.startOffset) &&
        sameEndpoint(cur.endNode, cur.endOffset, ownWriteTarget.endNode, ownWriteTarget.endOffset)
      );
    }

    function evaluateLive(sel, cur, anchor, side, pt) {
      if (!pt) return false;
      const own = isOwnRange(cur);
      const validSystem = systemRange && systemRange.bubble === cur.bubble ? systemRange : null;
      const base = own && validSystem ? validSystem : cur;
      if (!own) systemRange = cur;
      const override = computeOverride(base, anchor, side, pt.x, pt.y);
      const target = override || (own && validSystem ? { side, ...validSystem } : null);
      if (!target) return false;
      if (
        sameEndpoint(cur.startNode, cur.startOffset, target.startNode, target.startOffset) &&
        sameEndpoint(cur.endNode, cur.endOffset, target.endNode, target.endOffset)
      ) {
        return false;
      }
      applyRange(sel, target);
      return true;
    }

    function toPagePoint(nx, ny, downX, downY) {
      if (!coordOffset && pageDown && typeof downX === "number" && typeof downY === "number") {
        coordOffset = { dx: pageDown.x - downX, dy: pageDown.y - downY };
      }
      const dx = coordOffset ? coordOffset.dx : 0;
      const dy = coordOffset ? coordOffset.dy : 0;
      return { x: nx + dx, y: ny + dy };
    }

    function armPostLift(sel, anchor, side, pt) {
      clearPostLift();
      const pending = { x: pt.x, y: pt.y, anchor, side, timerId: null };
      pending.timerId = setTimer(() => {
        try {
          if (postLiftPending !== pending) return;
          postLiftPending = null;
          const liveSel = typeof window !== "undefined" ? window.getSelection() : sel;
          const cur = readBubbleRange(liveSel);
          if (!cur || cur.bubble !== pending.anchor.bubble) return;
          const liveSide = determineSide(cur, pending.anchor, pending.side);
          if (!liveSide) return;
          const target = computeOverride(cur, pending.anchor, liveSide, pending.x, pending.y);
          if (target) applyRange(liveSel, target);
        } catch (_err) {}
      }, postLiftMs);
      postLiftPending = pending;
    }

    function onTouchStart(sel, touches) {
      try {
        if (!touches || touches.length === 0) return;
        touchSeq += 1;
        if (touches.length > 1 || multiTouch) {
          multiTouch = true;
          clearPostLift();
          clearDragState();
          return;
        }
        clearPostLift();
        clearTouchCancelTimer();
        const t = touches[0];
        touchDown = true;
        pageDown = { x: t.clientX, y: t.clientY };
        coordOffset = null;
        hadSelectionOnDown = Boolean(sel && sel.rangeCount > 0 && !sel.isCollapsed);
        nearHandleOnDown = hadSelectionOnDown ? isPointNearSelectionHandle(sel, t.clientX, t.clientY) : false;
        downRange = hadSelectionOnDown ? readBubbleRange(sel) : null;
        if (hadSelectionOnDown && !downRange) {
          const r = sel.getRangeAt(0);
          downRange = {
            startNode: r.startContainer,
            startOffset: r.startOffset,
            endNode: r.endContainer,
            endOffset: r.endOffset,
            bubble: null,
          };
        }
        selectionAppeared = false;
        handleDragging = false;
        gestureClass = classifyTouchGesture({
          hadSelectionOnTouchDown: hadSelectionOnDown,
          nearHandleOnTouchDown: nearHandleOnDown,
          selectionAppearedDuringTouch: false,
        });
        initialAnchor = null;
        activeSide = null;
        lastFinger = null;
        systemRange = null;
        ownWriteTarget = null;
        followRequestedSeq = 0;
      } catch (_err) {
        clearPostLift();
        clearDragState();
      }
    }

    function onTouchEnd(remainingTouchesCount) {
      if (remainingTouchesCount === 0) {
        multiTouch = false;
        if (touchDown && !selectionAppeared && !handleDragging) {
          clearDragState();
        }
      }
    }

    function onTouchCancel(remainingTouchesCount) {
      if (remainingTouchesCount === 0) {
        multiTouch = false;
        if (touchDown && !selectionAppeared && !handleDragging) {
          clearTouchCancelTimer();
          const seq = touchSeq;
          touchCancelTimer = setTimer(() => {
            touchCancelTimer = null;
            if (touchDown && !selectionAppeared && !handleDragging && touchSeq === seq) {
              clearDragState();
            }
          }, nearHandleOnDown ? 500 : 150);
        }
      }
    }

    function onNativeTouch(sel, seq, phase, x, y, downX, downY) {
      try {
        if (typeof seq !== "number" || seq !== touchSeq || seq !== followRequestedSeq) {
          return;
        }
        if (phase === "cancelled") {
          clearPostLift();
          clearDragState();
          return;
        }
        if (phase === "start" || phase === "move") {
          if (!touchDown || multiTouch || gestureClass !== "coarse_long_press" || !initialAnchor) return;
          const pt = toPagePoint(x, y, downX, downY);
          lastFinger = pt;
          const cur = readBubbleRange(sel);
          if (!cur || cur.bubble !== initialAnchor.bubble) return;
          const side = determineSide(cur, initialAnchor, activeSide);
          if (!side) return;
          activeSide = side;
          evaluateLive(sel, cur, initialAnchor, side, pt);
          return;
        }
        if (phase === "ended") {
          if (handleDragging && gestureClass === "handle_drag") {
            clearDragState();
            document.dispatchEvent(new Event(HANDLE_LIFT_EVENT));
            return;
          }
          const anchor = initialAnchor;
          const side = activeSide;
          const prevFinger = lastFinger;
          const wasCoarse = gestureClass === "coarse_long_press";
          const rawPt = toPagePoint(x, y, downX, downY);
          // Small thumb roll (<= 6 pt) on lift keeps what was shown at the last point.
          const liftPt =
            prevFinger && Math.hypot(rawPt.x - prevFinger.x, rawPt.y - prevFinger.y) <= 6
              ? prevFinger
              : rawPt;
          if (wasCoarse && anchor) {
            // Evaluate live BEFORE clearDragState so remembered systemRange can be restored if needed.
            const cur = readBubbleRange(sel);
            if (cur && cur.bubble === anchor.bubble) {
              const liveSide = determineSide(cur, anchor, side);
              if (liveSide) {
                evaluateLive(sel, cur, anchor, liveSide, liftPt);
              }
            }
            clearDragState();
            armPostLift(sel, anchor, side, liftPt);
          } else {
            clearDragState();
          }
        }
      } catch (_err) {
        clearPostLift();
        clearDragState();
      }
    }

    function onSelectionChange(sel) {
      try {
        if (!touchDown && !postLiftPending) return;
        const cur = readBubbleRange(sel);
        if (!cur) {
          if (!touchDown) clearPostLift();
          return;
        }
        if (
          ownWriteTarget &&
          nowFn() <= ownWriteTarget.untilMs &&
          sameEndpoint(cur.startNode, cur.startOffset, ownWriteTarget.startNode, ownWriteTarget.startOffset) &&
          sameEndpoint(cur.endNode, cur.endOffset, ownWriteTarget.endNode, ownWriteTarget.endOffset)
        ) {
          return;
        }

        // During the 35 ms post-lift window, correct every system range idempotently until timer expires.
        if (!touchDown && postLiftPending) {
          if (cur.bubble !== postLiftPending.anchor.bubble) {
            clearPostLift();
            return;
          }
          const side = determineSide(cur, postLiftPending.anchor, postLiftPending.side);
          if (!side) return;
          const target = computeOverride(cur, postLiftPending.anchor, side, postLiftPending.x, postLiftPending.y);
          if (target) applyRange(sel, target);
          return;
        }

        if (!touchDown || multiTouch) return;

        // A handle drag keeps one end of the standing selection fixed; if BOTH ends differ,
        // the user long-pressed a new word beside it — start a fresh coarse gesture.
        if (
          nearHandleOnDown &&
          !selectionAppeared &&
          !handleDragging &&
          downRange &&
          !sameEndpoint(cur.startNode, cur.startOffset, downRange.startNode, downRange.startOffset) &&
          !sameEndpoint(cur.endNode, cur.endOffset, downRange.endNode, downRange.endOffset)
        ) {
          nearHandleOnDown = false;
        }

        if (gestureClass === "handle_drag" && nearHandleOnDown && !handleDragging && downRange && downRange.bubble && cur.bubble === downRange.bubble &&
            (!sameEndpoint(cur.startNode, cur.startOffset, downRange.startNode, downRange.startOffset) ||
             !sameEndpoint(cur.endNode, cur.endOffset, downRange.endNode, downRange.endOffset))) {
          handleDragging = true;
          clearTouchCancelTimer();
          followRequestedSeq = touchSeq;
          onRequestFollow(touchSeq, "handle");
          return;
        }

        if (!selectionAppeared && !nearHandleOnDown) {
          selectionAppeared = true;
          clearTouchCancelTimer();
          gestureClass = classifyTouchGesture({
            hadSelectionOnTouchDown: hadSelectionOnDown,
            nearHandleOnTouchDown: nearHandleOnDown,
            selectionAppearedDuringTouch: true,
          });
          if (gestureClass === "coarse_long_press") {
            initialAnchor = cur;
            activeSide = null;
            followRequestedSeq = touchSeq;
            onRequestFollow(touchSeq, "coarse");
          }
          return;
        }

        if (gestureClass === "coarse_long_press" && initialAnchor && cur.bubble === initialAnchor.bubble) {
          const side = determineSide(cur, initialAnchor, activeSide);
          if (!side) return;
          activeSide = side;
          evaluateLive(sel, cur, initialAnchor, side, lastFinger);
        }
      } catch (_err) {}
    }

    return { onTouchStart, onTouchEnd, onTouchCancel, onNativeTouch, onSelectionChange };
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = {
      isProtectedPunctuationBoundary,
      graphemeTokens,
      classifyTouchGesture,
      shouldTakeCandidateByRects,
      isPointNearSelectionHandle,
      findCandidateFromSystemEdge,
      createCoarseSelectionGuard,
    };
  }

  if (typeof window !== "undefined" && typeof document !== "undefined") {
    try {
      const expectedOrigin = typeof __AVIBE_INSTANCE_ORIGIN === "string" ? __AVIBE_INSTANCE_ORIGIN : null;
      if (!expectedOrigin || window !== window.top || window.opener || window.location.origin !== expectedOrigin) return;
      if (window.__avibeSelectionEndGuardInstalled) return;
      window.__avibeSelectionEndGuardInstalled = true;

      const guard = createCoarseSelectionGuard({
        onRequestFollow: (seq, mode) => {
          window.webkit?.messageHandlers?.avibeSelectionFollow?.postMessage(
            mode === "handle" ? { seq, mode } : { seq }
          );
        },
      });
      document.addEventListener("touchstart", (e) => guard.onTouchStart(window.getSelection(), e.touches), { capture: true, passive: true });
      document.addEventListener("touchend", (e) => guard.onTouchEnd(e.touches ? e.touches.length : 0), { capture: true, passive: true });
      document.addEventListener("touchcancel", (e) => guard.onTouchCancel(e.touches ? e.touches.length : 0), { capture: true, passive: true });
      document.addEventListener("selectionchange", () => guard.onSelectionChange(window.getSelection()), true);
      window.__avibeSelectionTouch = (seq, phase, x, y, downX, downY) => {
        guard.onNativeTouch(window.getSelection(), seq, phase, x, y, downX, downY);
      };
    } catch (_err) {}
  }
})();
