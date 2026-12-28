(() => {
  "use strict";

  const BUBBLE_SELECTOR = "[data-message-bubble], [data-own-bubble]";
  const BLOCK_TAGS = new Set([
    "ADDRESS", "BLOCKQUOTE", "DD", "DIV", "DT",
    "H1", "H2", "H3", "H4", "H5", "H6",
    "LI", "P", "PRE", "TD", "TH", "TR",
  ]);
  const SPACE_RE = /\s/;
  const PUNCT_RE = /\p{P}/u;
  const CJK_RE = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/u;
  const FULLWIDTH_PUNCT_RE =
    /[\u3000-\u303F\uFE10-\uFE1F\uFE30-\uFE4F\uFE50-\uFE6F\uFF01-\uFF0F\uFF1A-\uFF20\uFF3B-\uFF40\uFF5B-\uFF65]/u;
  const graphemeSegmenter =
    typeof Intl !== "undefined" && typeof Intl.Segmenter === "function"
      ? new Intl.Segmenter(undefined, { granularity: "grapheme" })
      : null;

  function isSpace(ch) {
    return Boolean(ch) && SPACE_RE.test(ch);
  }

  function isPunct(ch) {
    return Boolean(ch) && PUNCT_RE.test(ch);
  }

  function isCJK(ch) {
    return Boolean(ch) && CJK_RE.test(ch);
  }

  function isFullWidthPunct(ch) {
    return Boolean(ch) && PUNCT_RE.test(ch) && FULLWIDTH_PUNCT_RE.test(ch);
  }

  /**
   * Pure rule: true iff the boundary touches a punctuation mark AND has a CJK
   * character or a full-width punctuation mark on one side, with no whitespace
   * on the inside edge of the selection.
   */
  function isProtectedPunctuationBoundary(leftChar, rightChar, side) {
    const left = leftChar || "";
    const right = rightChar || "";
    if (!left && !right) return false;
    const inside = side === "start" ? right : left;
    if (isSpace(inside)) return false;
    if (!isPunct(left) && !isPunct(right)) return false;
    return isFullWidthPunct(left) || isFullWidthPunct(right) || isCJK(left) || isCJK(right);
  }

  /**
   * Splits a string into grapheme tokens `{ text, start, end }` (UTF-16 offsets)
   * so emojis, surrogate pairs, skin-tone modifiers, and ZWJ clusters are never cut.
   */
  function graphemeTokens(text) {
    if (!text) return [];
    const tokens = [];
    if (graphemeSegmenter) {
      for (const seg of graphemeSegmenter.segment(text)) {
        tokens.push({ text: seg.segment, start: seg.index, end: seg.index + seg.segment.length });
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

  /**
   * Pure gesture classifier: distinguishes the coarse long-press-drag gesture
   * from a handle drag on an existing selection, tap, or scroll.
   */
  function classifyTouchGesture({
    hadSelectionOnTouchDown,
    nearHandleOnTouchDown,
    selectionAppearedDuringTouch,
  }) {
    if (!hadSelectionOnTouchDown && selectionAppearedDuringTouch) {
      return "coarse_long_press";
    }
    if (hadSelectionOnTouchDown && nearHandleOnTouchDown) {
      return "handle_drag";
    }
    if (hadSelectionOnTouchDown && !nearHandleOnTouchDown && selectionAppearedDuringTouch) {
      return "coarse_long_press";
    }
    return "other";
  }

  function sameVisualLine(a, b) {
    if (!a || !b) return false;
    const tol = Math.max(a.height, b.height, 8) * 0.5;
    return Math.abs(a.top - b.top) <= tol;
  }

  /**
   * Pure geometric check using fresh rectangles of:
   * - `markRect`: the punctuation mark beside candidate C
   * - `wordRect`: the single grapheme between C and the rest of the word
   * - `edgeRect`: the outermost grapheme at the system's edge (E or S)
   *
   * Rules:
   * 1. `wordRect` and `edgeRect` must lie on the same visual line (never pull back
   *    up a line when the system's edge is already on a later line beyond the word).
   * 2. Same visual line (`markRect` and `wordRect`): take C iff `fingerX` is on C's
   *    side of `wordRect`'s horizontal midpoint.
   * 3. Wrapped across a line break (`markRect` ends line 1, `wordRect` starts line 2):
   *    - Reject if the system's edge has already moved past `fingerX` deep into line 2.
   *    - Otherwise decide by which is nearer in `x` (`markEdgeX` vs `wordMidX`).
   *    - Tie-break by `y` (`|fingerY - markMidY| <= |fingerY - wordMidY|`) ONLY when
   *      `|distToMarkX - distToWordX| <= 2` (x cannot decide).
   */
  function shouldTakeCandidateByRects({ side, markRect, wordRect, edgeRect, fingerX, fingerY }) {
    if (!markRect || !wordRect || !edgeRect) return false;
    if (typeof fingerX !== "number" || !Number.isFinite(fingerX)) return false;
    if (!sameVisualLine(wordRect, edgeRect)) return false;

    const wordMidX = (wordRect.left + wordRect.right) * 0.5;
    if (sameVisualLine(markRect, wordRect)) {
      return side === "end" ? fingerX <= wordMidX : fingerX >= wordMidX;
    }

    // Wrapped line break between mark and word.
    if (side === "end") {
      if (edgeRect.right >= fingerX && fingerX > wordRect.right + wordRect.width) {
        return false;
      }
    } else if (edgeRect.left <= fingerX && fingerX < wordRect.left - wordRect.width) {
      return false;
    }

    const markEdgeX = side === "end" ? markRect.right : markRect.left;
    const distToMarkX = Math.abs(fingerX - markEdgeX);
    const distToWordX = Math.abs(fingerX - wordMidX);
    if (Math.abs(distToMarkX - distToWordX) > 2) {
      return distToMarkX <= distToWordX;
    }
    if (typeof fingerY !== "number" || !Number.isFinite(fingerY)) return false;
    const markMidY = (markRect.top + markRect.bottom) * 0.5;
    const wordMidY = (wordRect.top + wordRect.bottom) * 0.5;
    return Math.abs(fingerY - markMidY) <= Math.abs(fingerY - wordMidY);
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
      const tag = el.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
      if (el.isContentEditable) return true;
      el = el.parentElement;
    }
    return false;
  }

  function sameEndpoint(aNode, aOff, bNode, bOff) {
    return aNode === bNode && aOff === bOff;
  }

  function isPointNearSelectionHandle(sel, x, y, pad = 44) {
    if (!sel || sel.rangeCount === 0 || sel.isCollapsed) return false;
    const rects = Array.from(sel.getRangeAt(0).getClientRects()).filter((r) => r.width > 0 || r.height > 0);
    if (rects.length === 0) return false;
    const first = rects[0];
    const last = rects[rects.length - 1];
    const firstMidY = (first.top + first.bottom) * 0.5;
    const lastMidY = (last.top + last.bottom) * 0.5;
    return (
      Math.hypot(x - first.left, y - (first.top - 6)) <= pad ||
      Math.hypot(x - first.left, y - firstMidY) <= pad ||
      Math.hypot(x - last.right, y - (last.bottom + 6)) <= pad ||
      Math.hypot(x - last.right, y - lastMidY) <= pad
    );
  }

  function freshCharRect(node, start, end) {
    const r = document.createRange();
    r.setStart(node, start);
    r.setEnd(node, end);
    const rect = r.getBoundingClientRect();
    return rect && (rect.width > 0 || rect.height > 0) ? rect : null;
  }

  function nextTextNodeInBlock(bubble, block, node, direction) {
    if (!bubble || !node || typeof document.createTreeWalker !== "function") return null;
    const walker = document.createTreeWalker(bubble, NodeFilter.SHOW_TEXT);
    walker.currentNode = node;
    while (true) {
      const candidate = direction < 0 ? walker.previousNode() : walker.nextNode();
      if (!candidate) return null;
      if (blockOf(candidate, bubble) !== block) return null;
      if (candidate.data && candidate.data.length > 0) return candidate;
    }
  }

  /**
   * Walks backward (side === "end") or forward (side === "start") from the
   * system's edge over non-punctuation, non-whitespace graphemes inside the
   * same block and bubble (never crossing `stopNode:stopOffset`).
   *
   * Returns `{ candidateNode, candidateOffset, markToken, wordToken, edgeToken }`
   * or `null` if no protected punctuation boundary sits immediately behind/ahead
   * of that word.
   */
  function findCandidateFromSystemEdge(bubble, edgeNode, edgeOffset, stopNode, stopOffset, side) {
    if (!edgeNode || edgeNode.nodeType !== 3) return null;
    const block = blockOf(edgeNode, bubble);
    const dir = side === "end" ? -1 : 1;

    let node = edgeNode;
    let tokens = graphemeTokens(node.data || "");
    let idx;
    if (dir < 0) {
      idx = -1;
      for (let i = tokens.length - 1; i >= 0; i--) {
        if (tokens[i].end <= edgeOffset) {
          idx = i;
          break;
        }
      }
    } else {
      idx = tokens.length;
      for (let i = 0; i < tokens.length; i++) {
        if (tokens[i].start >= edgeOffset) {
          idx = i;
          break;
        }
      }
    }

    let edgeToken = null;
    let wordToken = null;
    let wordCount = 0;

    while (true) {
      while (idx < 0 || idx >= tokens.length) {
        node = nextTextNodeInBlock(bubble, block, node, dir);
        if (!node) return null;
        tokens = graphemeTokens(node.data || "");
        idx = dir < 0 ? tokens.length - 1 : 0;
      }

      const tok = tokens[idx];
      // Never step across the gesture's initial word boundary.
      if (node === stopNode) {
        if (dir < 0 && tok.start < stopOffset) return null;
        if (dir > 0 && tok.end > stopOffset) return null;
      }

      const ch = tok.text;
      if (isSpace(ch)) return null;

      if (isPunct(ch)) {
        if (wordCount === 0 || !wordToken || !edgeToken) return null;
        const leftChar = side === "end" ? ch : wordToken.text;
        const rightChar = side === "end" ? wordToken.text : ch;
        if (!isProtectedPunctuationBoundary(leftChar, rightChar, side)) return null;
        return {
          candidateNode: node,
          candidateOffset: side === "end" ? tok.end : tok.start,
          markToken: { node, start: tok.start, end: tok.end, text: ch },
          wordToken,
          edgeToken,
        };
      }

      const wrapped = { node, start: tok.start, end: tok.end, text: ch };
      if (!edgeToken) edgeToken = wrapped;
      wordToken = wrapped;
      wordCount += 1;
      idx += dir;
    }
  }

  function createCoarseSelectionGuard(options = {}) {
    const nowFn =
      options.nowFn ||
      (() => (typeof performance !== "undefined" ? performance.timeOrigin + performance.now() : Date.now()));
    const setTimer = options.setTimer || ((fn, ms) => setTimeout(fn, ms));
    const clearTimer = options.clearTimer || ((id) => clearTimeout(id));
    const postLiftFallbackMs = typeof options.postLiftFallbackMs === "number" ? options.postLiftFallbackMs : 35;

    let touchDown = false;
    let hadSelectionOnTouchDown = false;
    let nearHandleOnTouchDown = false;
    let selectionAppearedDuringTouch = false;
    let gestureClass = "other";

    let initialAnchor = null; // { startNode, startOffset, endNode, endOffset, bubble }
    let activeSide = null; // "end" | "start" | null
    let lastFingerX = null;
    let lastFingerY = null;
    let ownWriteTarget = null; // { startNode, startOffset, endNode, endOffset, untilMs }
    let postLiftPending = null; // { x, y, anchor, side, consumed, timerId }

    function clearPostLift() {
      if (postLiftPending && postLiftPending.timerId !== null) {
        clearTimer(postLiftPending.timerId);
      }
      postLiftPending = null;
    }

    function clearDragState() {
      touchDown = false;
      initialAnchor = null;
      activeSide = null;
      lastFingerX = null;
      lastFingerY = null;
    }

    function readBubbleRange(sel) {
      if (!sel || sel.rangeCount === 0 || sel.isCollapsed) return null;
      const r = sel.getRangeAt(0);
      if (
        isEditableNode(r.startContainer) ||
        isEditableNode(r.endContainer) ||
        (typeof document !== "undefined" && isEditableNode(document.activeElement))
      ) {
        return null;
      }
      const startBubble = bubbleOf(r.startContainer);
      if (!startBubble) return null;
      if (bubbleOf(r.endContainer) !== startBubble) return null;
      return {
        startNode: r.startContainer,
        startOffset: r.startOffset,
        endNode: r.endContainer,
        endOffset: r.endOffset,
        bubble: startBubble,
      };
    }

    function determineSide(cur, anchor, fallbackSide) {
      const startSame = sameEndpoint(cur.startNode, cur.startOffset, anchor.startNode, anchor.startOffset);
      const endSame = sameEndpoint(cur.endNode, cur.endOffset, anchor.endNode, anchor.endOffset);
      if (startSame && !endSame) return "end";
      if (endSame && !startSame) return "start";
      if (startSame && endSame) return fallbackSide;
      return null;
    }

    /**
     * Single shared decision function used in all three moments:
     * 1) on a system selectionchange during drag,
     * 2) on a touch move during drag,
     * 3) once after lift on the system's committed range using the lift's (x, y).
     */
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
      if (!shouldTakeCandidateByRects({ side, markRect, wordRect, edgeRect, fingerX, fingerY })) {
        return null;
      }

      if (side === "end") {
        return {
          startNode: anchor.startNode,
          startOffset: anchor.startOffset,
          endNode: cand.candidateNode,
          endOffset: cand.candidateOffset,
        };
      }
      return {
        startNode: cand.candidateNode,
        startOffset: cand.candidateOffset,
        endNode: anchor.endNode,
        endOffset: anchor.endOffset,
      };
    }

    function applyRange(sel, target) {
      sel.setBaseAndExtent(target.startNode, target.startOffset, target.endNode, target.endOffset);
      ownWriteTarget = {
        startNode: target.startNode,
        startOffset: target.startOffset,
        endNode: target.endNode,
        endOffset: target.endOffset,
        untilMs: nowFn() + 140,
      };
    }

    function evaluateAndApply(sel, cur, anchor, side, fingerX, fingerY) {
      const target = computeOverride(cur, anchor, side, fingerX, fingerY);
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

    function onNativeTouch(sel, phase, x, y) {
      try {
        if (phase === "touchesBegan") {
          clearPostLift();
          touchDown = true;
          const cur = readBubbleRange(sel);
          hadSelectionOnTouchDown = Boolean(cur) || Boolean(sel && sel.rangeCount > 0 && !sel.isCollapsed);
          nearHandleOnTouchDown = hadSelectionOnTouchDown ? isPointNearSelectionHandle(sel, x, y) : false;
          selectionAppearedDuringTouch = false;
          gestureClass = classifyTouchGesture({
            hadSelectionOnTouchDown,
            nearHandleOnTouchDown,
            selectionAppearedDuringTouch,
          });
          initialAnchor = null;
          activeSide = null;
          lastFingerX = x;
          lastFingerY = y;
          return;
        }

        if (phase === "touchesMoved" && touchDown) {
          lastFingerX = x;
          lastFingerY = y;
          if (gestureClass !== "coarse_long_press" || !initialAnchor) return;
          const cur = readBubbleRange(sel);
          if (!cur || cur.bubble !== initialAnchor.bubble) return;
          const side = determineSide(cur, initialAnchor, activeSide);
          if (!side) return;
          activeSide = side;
          evaluateAndApply(sel, cur, initialAnchor, side, x, y);
          return;
        }

        if (phase === "touchesEnded") {
          const finalClass = gestureClass;
          const anchor = initialAnchor;
          const side = activeSide;
          clearDragState();

          if (finalClass === "coarse_long_press" && anchor && side) {
            clearPostLift();
            const pending = { x, y, anchor, side, consumed: false, timerId: null };
            pending.timerId = setTimer(() => {
              try {
                if (pending.consumed) return;
                pending.consumed = true;
                postLiftPending = null;
                const liveSel = typeof window !== "undefined" ? window.getSelection() : sel;
                const cur = readBubbleRange(liveSel);
                if (!cur || cur.bubble !== pending.anchor.bubble) return;
                const liveSide = determineSide(cur, pending.anchor, pending.side);
                if (!liveSide) return;
                evaluateAndApply(liveSel, cur, pending.anchor, liveSide, pending.x, pending.y);
              } catch (_err) {}
            }, postLiftFallbackMs);
            postLiftPending = pending;
          }
          return;
        }

        if (phase === "touchesCancelled") {
          clearPostLift();
          clearDragState();
        }
      } catch (_err) {
        clearPostLift();
        clearDragState();
      }
    }

    function onSelectionChange(sel) {
      try {
        const now = nowFn();
        const cur = readBubbleRange(sel);
        if (!cur) {
          if (!touchDown) {
            clearPostLift();
          }
          return;
        }

        if (
          ownWriteTarget &&
          now <= ownWriteTarget.untilMs &&
          sameEndpoint(cur.startNode, cur.startOffset, ownWriteTarget.startNode, ownWriteTarget.startOffset) &&
          sameEndpoint(cur.endNode, cur.endOffset, ownWriteTarget.endNode, ownWriteTarget.endOffset)
        ) {
          return;
        }

        // Post-lift: only consume once we actually change the system's committed range.
        // A late event that already shows the desired range does NOT consume pending.
        if (!touchDown && postLiftPending && !postLiftPending.consumed) {
          const pending = postLiftPending;
          if (cur.bubble !== pending.anchor.bubble) {
            clearPostLift();
            return;
          }
          const side = determineSide(cur, pending.anchor, pending.side);
          if (!side) return;
          if (evaluateAndApply(sel, cur, pending.anchor, side, pending.x, pending.y)) {
            pending.consumed = true;
            clearPostLift();
          }
          return;
        }

        if (!touchDown) return;

        if (!selectionAppearedDuringTouch && !nearHandleOnTouchDown) {
          selectionAppearedDuringTouch = true;
          gestureClass = classifyTouchGesture({
            hadSelectionOnTouchDown,
            nearHandleOnTouchDown,
            selectionAppearedDuringTouch,
          });
          if (gestureClass === "coarse_long_press") {
            initialAnchor = cur;
            activeSide = null;
          }
          return;
        }

        if (gestureClass === "coarse_long_press" && initialAnchor) {
          if (cur.bubble !== initialAnchor.bubble) return;
          const side = determineSide(cur, initialAnchor, activeSide);
          if (!side) return;
          activeSide = side;
          evaluateAndApply(sel, cur, initialAnchor, side, lastFingerX, lastFingerY);
        }
      } catch (_err) {}
    }

    return { onNativeTouch, onSelectionChange };
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = {
      isProtectedPunctuationBoundary,
      graphemeTokens,
      classifyTouchGesture,
      shouldTakeCandidateByRects,
      findCandidateFromSystemEdge,
      createCoarseSelectionGuard,
    };
  }

  if (typeof window !== "undefined" && typeof document !== "undefined") {
    try {
      const expectedOrigin = typeof __AVIBE_INSTANCE_ORIGIN === "string" ? __AVIBE_INSTANCE_ORIGIN : null;
      if (!expectedOrigin) return;
      if (window !== window.top || window.opener) return;
      if (window.location.origin !== expectedOrigin) return;
      if (window.__avibeSelectionEndGuardInstalled) return;
      window.__avibeSelectionEndGuardInstalled = true;

      const guard = createCoarseSelectionGuard();
      document.addEventListener(
        "selectionchange",
        () => {
          guard.onSelectionChange(window.getSelection());
        },
        true
      );
      window.__avibeSelectionTouch = (phase, x, y) => {
        guard.onNativeTouch(window.getSelection(), phase, x, y);
      };
    } catch (_err) {}
  }
})();
