(() => {
  "use strict";

  const BUBBLE_SELECTOR = "[data-message-bubble], [data-own-bubble]";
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
   * Pure check: never cut a UTF-16 surrogate pair or a multi-codepoint grapheme
   * cluster (emoji with skin tone, ZWJ sequence, regional flag, combining mark).
   */
  function isSafeGraphemeBoundary(text, offset) {
    if (typeof text !== "string" || !Number.isInteger(offset)) return false;
    if (offset < 0 || offset > text.length) return false;
    if (offset === 0 || offset === text.length) return true;
    const prevCode = text.charCodeAt(offset - 1);
    const nextCode = text.charCodeAt(offset);
    if (prevCode >= 0xd800 && prevCode <= 0xdbff && nextCode >= 0xdc00 && nextCode <= 0xdfff) {
      return false;
    }
    if (graphemeSegmenter) {
      const winStart = Math.max(0, offset - 24);
      const winEnd = Math.min(text.length, offset + 24);
      const localTarget = offset - winStart;
      for (const seg of graphemeSegmenter.segment(text.slice(winStart, winEnd))) {
        if (seg.index === localTarget) return true;
        if (seg.index > localTarget) return false;
      }
      return false;
    }
    return true;
  }

  function splitGraphemes(text) {
    if (!text) return [];
    if (graphemeSegmenter) {
      const out = [];
      for (const seg of graphemeSegmenter.segment(text)) out.push(seg.segment);
      return out;
    }
    return Array.from(text);
  }

  function readBoundaryGraphemesInString(text, offset) {
    if (typeof text !== "string" || offset < 0 || offset > text.length) {
      return { leftChar: "", rightChar: "" };
    }
    const leftSlice = text.slice(Math.max(0, offset - 24), offset);
    const rightSlice = text.slice(offset, Math.min(text.length, offset + 24));
    const leftParts = splitGraphemes(leftSlice);
    const rightParts = splitGraphemes(rightSlice);
    return {
      leftChar: leftParts.length ? leftParts[leftParts.length - 1] : "",
      rightChar: rightParts.length ? rightParts[0] : "",
    };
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

  /**
   * Pure visual-line merger: collapses a range's client rects into distinct
   * visual lines ordered top-to-bottom.
   */
  function mergeLineRects(rects) {
    const valid = (rects || []).filter((r) => r && (r.width > 0 || r.height > 0));
    const sorted = valid.slice().sort((a, b) => a.top - b.top || a.left - b.left);
    const lines = [];
    for (const r of sorted) {
      const midY = (r.top + r.bottom) * 0.5;
      const last = lines[lines.length - 1];
      if (last && midY >= last.top - 2 && midY <= last.bottom + 2) {
        last.top = Math.min(last.top, r.top);
        last.bottom = Math.max(last.bottom, r.bottom);
        last.left = Math.min(last.left, r.left);
        last.right = Math.max(last.right, r.right);
        last.midY = (last.top + last.bottom) * 0.5;
      } else {
        lines.push({
          top: r.top,
          bottom: r.bottom,
          left: r.left,
          right: r.right,
          midY,
        });
      }
    }
    return lines;
  }

  /**
   * Pure line selector: returns the visual line Y where the system's moving end
   * stands, plus the adjacent line before a line break if the range spans lines.
   */
  function candidateLineYsForSide(lines, side) {
    if (!lines || lines.length === 0) return [];
    if (side === "start") {
      return lines.length >= 2 ? [lines[0].midY, lines[1].midY] : [lines[0].midY];
    }
    const last = lines.length - 1;
    return lines.length >= 2 ? [lines[last].midY, lines[last - 1].midY] : [lines[last].midY];
  }

  /**
   * Pure hard-bound check on comparable endpoints:
   * - `candidate` must lie strictly within the last word the system just added
   *   or left out: between `min(prevSys, currSys)` and `max(prevSys, currSys)`.
   * - `candidate` must stay on the active side of the gesture's initial word
   *   (`>= anchorBound` for forward end, `<= anchorBound` for backward start).
   */
  function isWithinLastWordBound(cmpPrev, cmpCurr, cmpAnchor, side) {
    const between = (cmpPrev >= 0 && cmpCurr <= 0) || (cmpPrev <= 0 && cmpCurr >= 0);
    if (!between) return false;
    if (side === "end") return cmpAnchor >= 0;
    if (side === "start") return cmpAnchor <= 0;
    return false;
  }

  function bubbleOf(node) {
    if (!node) return null;
    const el = node.nodeType === 1 ? node : node.parentElement;
    return el && typeof el.closest === "function" ? el.closest(BUBBLE_SELECTOR) : null;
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

  function comparePositions(nodeA, offA, nodeB, offB) {
    if (nodeA === nodeB) return offA - offB;
    const rA = document.createRange();
    rA.setStart(nodeA, offA);
    rA.collapse(true);
    const rB = document.createRange();
    rB.setStart(nodeB, offB);
    rB.collapse(true);
    return rA.compareBoundaryPoints(Range.START_TO_START, rB);
  }

  function adjacentTextInBubble(bubble, textNode, direction) {
    if (!bubble || !textNode || typeof document.createTreeWalker !== "function") return "";
    const walker = document.createTreeWalker(bubble, NodeFilter.SHOW_TEXT);
    walker.currentNode = textNode;
    const next = direction < 0 ? walker.previousNode() : walker.nextNode();
    return next && typeof next.data === "string" ? next.data : "";
  }

  function readBoundaryGraphemesInDOM(bubble, node, offset) {
    if (!node || node.nodeType !== 3) return { leftChar: "", rightChar: "" };
    const data = node.data || "";
    const local = readBoundaryGraphemesInString(data, offset);
    let leftChar = local.leftChar;
    let rightChar = local.rightChar;
    if (!leftChar && offset === 0) {
      const prevData = adjacentTextInBubble(bubble, node, -1);
      if (prevData) leftChar = readBoundaryGraphemesInString(prevData, prevData.length).leftChar;
    }
    if (!rightChar && offset === data.length) {
      const nextData = adjacentTextInBubble(bubble, node, 1);
      if (nextData) rightChar = readBoundaryGraphemesInString(nextData, 0).rightChar;
    }
    return { leftChar, rightChar };
  }

  function isPointNearSelectionHandle(sel, x, y, pad = 44) {
    if (!sel || sel.rangeCount === 0 || sel.isCollapsed) return false;
    const range = sel.getRangeAt(0);
    const lines = mergeLineRects(Array.from(range.getClientRects()));
    if (lines.length === 0) return false;
    const first = lines[0];
    const last = lines[lines.length - 1];
    const nearStart =
      Math.hypot(x - first.left, y - (first.top - 6)) <= pad ||
      Math.hypot(x - first.left, y - first.midY) <= pad;
    const nearEnd =
      Math.hypot(x - last.right, y - (last.bottom + 6)) <= pad ||
      Math.hypot(x - last.right, y - last.midY) <= pad;
    return nearStart || nearEnd;
  }

  function createCoarseSelectionGuard(options = {}) {
    const nowFn = options.nowFn || (() => (typeof performance !== "undefined" ? performance.timeOrigin + performance.now() : Date.now()));
    const setTimer = options.setTimer || ((fn, ms) => setTimeout(fn, ms));
    const clearTimer = options.clearTimer || ((id) => clearTimeout(id));
    const postLiftFallbackMs = typeof options.postLiftFallbackMs === "number" ? options.postLiftFallbackMs : 35;

    let touchDown = false;
    let hadSelectionOnTouchDown = false;
    let nearHandleOnTouchDown = false;
    let selectionAppearedDuringTouch = false;
    let gestureClass = "other";

    let initialAnchor = null; // { startNode, startOffset, endNode, endOffset, bubble }
    let sysState = null; // { side, prevEdge, currEdge, startNode, startOffset, endNode, endOffset, lines }
    let lastFingerX = null;
    let activeTarget = null; // { side, startNode, startOffset, endNode, endOffset, bubble }
    let ownWriteTarget = null; // { startNode, startOffset, endNode, endOffset, untilMs }
    let postLiftPending = null; // { target, consumed, timerId }

    function clearPostLift() {
      if (postLiftPending && postLiftPending.timerId !== null) {
        clearTimer(postLiftPending.timerId);
      }
      postLiftPending = null;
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
      const endBubble = bubbleOf(r.endContainer);
      if (startBubble !== endBubble) return null;
      return {
        startNode: r.startContainer,
        startOffset: r.startOffset,
        endNode: r.endContainer,
        endOffset: r.endOffset,
        bubble: startBubble,
        lines: mergeLineRects(Array.from(r.getClientRects())),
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

    function resolveCandidateTarget(fingerX) {
      if (!initialAnchor || !sysState || typeof fingerX !== "number") return null;
      if (typeof document === "undefined" || typeof document.caretRangeFromPoint !== "function") return null;
      const { side, prevEdge, currEdge, lines } = sysState;
      if (!side || !prevEdge || !currEdge) return null;
      if (sameEndpoint(prevEdge.node, prevEdge.offset, currEdge.node, currEdge.offset)) return null;

      const anchorBound =
        side === "end"
          ? { node: initialAnchor.endNode, offset: initialAnchor.endOffset }
          : { node: initialAnchor.startNode, offset: initialAnchor.startOffset };

      const lineYs = candidateLineYsForSide(lines, side);
      for (const lineY of lineYs) {
        const caretRange = document.caretRangeFromPoint(fingerX, lineY);
        if (!caretRange || !caretRange.startContainer || caretRange.startContainer.nodeType !== 3) continue;
        const cNode = caretRange.startContainer;
        const cOff = caretRange.startOffset;
        if (isEditableNode(cNode) || bubbleOf(cNode) !== initialAnchor.bubble) continue;
        if (!isSafeGraphemeBoundary(cNode.data || "", cOff)) continue;

        // Must differ from system's current edge and lie strictly within the last word added/omitted.
        if (sameEndpoint(cNode, cOff, currEdge.node, currEdge.offset)) continue;
        const cmpPrev = comparePositions(cNode, cOff, prevEdge.node, prevEdge.offset);
        const cmpCurr = comparePositions(cNode, cOff, currEdge.node, currEdge.offset);
        const cmpAnchor = comparePositions(cNode, cOff, anchorBound.node, anchorBound.offset);
        if (!isWithinLastWordBound(cmpPrev, cmpCurr, cmpAnchor, side)) continue;

        const { leftChar, rightChar } = readBoundaryGraphemesInDOM(initialAnchor.bubble, cNode, cOff);
        if (!isProtectedPunctuationBoundary(leftChar, rightChar, side)) continue;

        if (side === "end") {
          return {
            side,
            startNode: initialAnchor.startNode,
            startOffset: initialAnchor.startOffset,
            endNode: cNode,
            endOffset: cOff,
            bubble: initialAnchor.bubble,
          };
        }
        return {
          side,
          startNode: cNode,
          startOffset: cOff,
          endNode: initialAnchor.endNode,
          endOffset: initialAnchor.endOffset,
          bubble: initialAnchor.bubble,
        };
      }
      return null;
    }

    function updateSystemState(cur) {
      if (!initialAnchor) return;
      if (cur.bubble !== initialAnchor.bubble) {
        sysState = null;
        activeTarget = null;
        return;
      }
      const startUnchanged = sameEndpoint(
        cur.startNode, cur.startOffset, initialAnchor.startNode, initialAnchor.startOffset
      );
      const endUnchanged = sameEndpoint(
        cur.endNode, cur.endOffset, initialAnchor.endNode, initialAnchor.endOffset
      );

      let side = null;
      let newEdge = null;
      if (startUnchanged && !endUnchanged) {
        side = "end";
        newEdge = { node: cur.endNode, offset: cur.endOffset };
      } else if (endUnchanged && !startUnchanged) {
        side = "start";
        newEdge = { node: cur.startNode, offset: cur.startOffset };
      } else if (startUnchanged && endUnchanged) {
        // Back to the initial word itself.
        if (sysState && sysState.side) {
          side = sysState.side;
          newEdge =
            side === "end"
              ? { node: cur.endNode, offset: cur.endOffset }
              : { node: cur.startNode, offset: cur.startOffset };
        } else {
          sysState = null;
          activeTarget = null;
          return;
        }
      } else {
        sysState = null;
        activeTarget = null;
        return;
      }

      if (!sysState || sysState.side !== side) {
        const initEdge =
          side === "end"
            ? { node: initialAnchor.endNode, offset: initialAnchor.endOffset }
            : { node: initialAnchor.startNode, offset: initialAnchor.startOffset };
        sysState = {
          side,
          prevEdge: initEdge,
          currEdge: newEdge,
          lines: cur.lines,
        };
        return;
      }

      // Only shift prevEdge when the system's own moving edge actually changes;
      // repeated identical system overrides during live adjustment keep the same last-word bound.
      if (!sameEndpoint(sysState.currEdge.node, sysState.currEdge.offset, newEdge.node, newEdge.offset)) {
        sysState.prevEdge = sysState.currEdge;
        sysState.currEdge = newEdge;
        sysState.lines = cur.lines;
      } else if (cur.lines.length > sysState.lines.length) {
        sysState.lines = cur.lines;
      }
    }

    function applyLiveIfNeeded(sel) {
      if (!touchDown || gestureClass !== "coarse_long_press" || !initialAnchor || !sysState) return;
      const target = resolveCandidateTarget(lastFingerX);
      activeTarget = target;
      if (!target) return;
      const cur = readBubbleRange(sel);
      if (
        !cur ||
        !sameEndpoint(cur.startNode, cur.startOffset, target.startNode, target.startOffset) ||
        !sameEndpoint(cur.endNode, cur.endOffset, target.endNode, target.endOffset)
      ) {
        applyRange(sel, target);
      }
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
          sysState = null;
          lastFingerX = x;
          activeTarget = null;
          return;
        }

        if (phase === "touchesMoved" && touchDown) {
          lastFingerX = x;
          if (gestureClass === "coarse_long_press" && initialAnchor && sysState) {
            applyLiveIfNeeded(sel);
          }
          return;
        }

        if (phase === "touchesEnded" || phase === "reset_ended") {
          const finalClass = gestureClass;
          const targetToHold = activeTarget;
          touchDown = false;
          initialAnchor = null;
          sysState = null;
          activeTarget = null;
          lastFingerX = null;

          if (finalClass === "coarse_long_press" && targetToHold) {
            clearPostLift();
            const pending = { target: targetToHold, consumed: false, timerId: null };
            pending.timerId = setTimer(() => {
              try {
                if (pending.consumed) return;
                pending.consumed = true;
                postLiftPending = null;
                const liveSel = typeof window !== "undefined" ? window.getSelection() : sel;
                const cur = readBubbleRange(liveSel);
                if (!cur || cur.bubble !== pending.target.bubble) return;
                if (
                  !sameEndpoint(cur.startNode, cur.startOffset, pending.target.startNode, pending.target.startOffset) ||
                  !sameEndpoint(cur.endNode, cur.endOffset, pending.target.endNode, pending.target.endOffset)
                ) {
                  applyRange(liveSel, pending.target);
                }
              } catch (_err) {}
            }, postLiftFallbackMs);
            postLiftPending = pending;
          }
          return;
        }

        if (phase === "touchesCancelled") {
          clearPostLift();
          touchDown = false;
          initialAnchor = null;
          sysState = null;
          activeTarget = null;
          lastFingerX = null;
        }
      } catch (_err) {
        clearPostLift();
        touchDown = false;
        initialAnchor = null;
        sysState = null;
        activeTarget = null;
      }
    }

    function onSelectionChange(sel) {
      try {
        const now = nowFn();
        const cur = readBubbleRange(sel);
        if (!cur) {
          if (!touchDown) {
            clearPostLift();
            initialAnchor = null;
            sysState = null;
            activeTarget = null;
          }
          return;
        }

        if (
          ownWriteTarget &&
          now <= ownWriteTarget.untilMs &&
          sameEndpoint(cur.startNode, cur.startOffset, ownWriteTarget.startNode, ownWriteTarget.startOffset) &&
          sameEndpoint(cur.endNode, cur.endOffset, ownWriteTarget.endNode, ownWriteTarget.endOffset)
        ) {
          ownWriteTarget = null;
          return;
        }

        // One-shot restore right after WebKit's +1..7 ms post-lift gesture commit.
        if (!touchDown && postLiftPending && !postLiftPending.consumed) {
          const pending = postLiftPending;
          pending.consumed = true;
          clearPostLift();
          if (
            cur.bubble === pending.target.bubble &&
            (!sameEndpoint(cur.startNode, cur.startOffset, pending.target.startNode, pending.target.startOffset) ||
              !sameEndpoint(cur.endNode, cur.endOffset, pending.target.endNode, pending.target.endOffset))
          ) {
            applyRange(sel, pending.target);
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
            sysState = null;
            activeTarget = null;
          }
          return;
        }

        if (gestureClass === "coarse_long_press" && initialAnchor) {
          updateSystemState(cur);
          applyLiveIfNeeded(sel);
        }
      } catch (_err) {}
    }

    return { onNativeTouch, onSelectionChange };
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = {
      isProtectedPunctuationBoundary,
      isSafeGraphemeBoundary,
      readBoundaryGraphemesInString,
      classifyTouchGesture,
      mergeLineRects,
      candidateLineYsForSide,
      isWithinLastWordBound,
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
