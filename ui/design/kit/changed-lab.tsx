// SCRATCH, a prototype to try with a finger (never merged). A partner's rewritten message on the shipped
// chat page: the mark 「改过」 in the line under its bubble (the owner chose it on 2026-12-26: the mark first,
// then the time), and what a tap on it opens: the shipped dialog (a bottom sheet on a phone) with the
// message's versions, one at a time.
//   the mark      a pencil and the word, ink, a 44 px target lying over the line; mint with the unread dot
//                 while the change is news to him (the shipped rule decides, this only says it here)
//   已编辑         a message edited in the context page keeps no earlier words: the same form, in the time's
//                 grey, and no target: a statement, not a way in
//   the sheet     opens on the newest version; what that version changed against the one before is marked
//                 in the rendered message itself (taken out: struck and quiet; come in: on mint); the first
//                 version is plain, and so is one that was written anew (striking all of it reads as noise)
//   moving        ‹ › and a swipe go through time; the track under the text shows where he is among them and
//                 takes a finger. A version that arrives while the sheet is open moves nothing: the count
//                 grows and the way forward turns mint.
// The mark and the sheet's inside are put on from outside; nothing in src/ is touched.
import { type PointerEvent as ReactPointerEvent, useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';
import { ChevronLeft, ChevronRight } from 'lucide-react';

import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Markdown } from '@/components/ui/markdown';
import type { WorkbenchMessage } from '@/context/ApiContext';

import { chip, lab, type LabState, type Version } from './seen-lab';

const WORD = {
  rewritten: '改过',
  edited: '已编辑',
  of: (at: number, all: number) => `第 ${at} 版，共 ${all} 版`,
  anew: '重写',
  older: '上一版',
  newer: '下一版',
  close: '关闭',
};
const PENCIL =
  '<svg viewBox="0 0 24 24" class="size-3 shrink-0" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 20h9" /><path d="M16.4 3.6a2 2 0 0 1 2.8 2.8L7.5 18.1 3.5 19l.9-4L16.4 3.6z" /></svg>';
const PENCIL_URL = `data:image/svg+xml;utf8,${encodeURIComponent(
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="black" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.4 3.6a2 2 0 0 1 2.8 2.8L7.5 18.1 3.5 19l.9-4L16.4 3.6z"/></svg>',
)}`;

// ----- What changed between two wordings -----

type Part = { kind: 'same' | 'out' | 'in'; text: string };
/** Letter by letter: what was taken out, what stayed, what came in. */
function diff(before: string, after: string): Part[] {
  const a = Array.from(before);
  const b = Array.from(after);
  const table = Array.from({ length: a.length + 1 }, () => new Uint16Array(b.length + 1));
  for (let i = a.length - 1; i >= 0; i -= 1) {
    for (let j = b.length - 1; j >= 0; j -= 1) table[i][j] = a[i] === b[j] ? table[i + 1][j + 1] + 1 : Math.max(table[i + 1][j], table[i][j + 1]);
  }
  const parts: Part[] = [];
  const push = (kind: Part['kind'], text: string) => {
    const last = parts[parts.length - 1];
    if (last?.kind === kind) last.text += text;
    else parts.push({ kind, text });
  };
  let i = 0;
  let j = 0;
  while (i < a.length && j < b.length) {
    if (a[i] === b[j]) {
      push('same', a[i]);
      i += 1;
      j += 1;
    } else if (table[i + 1][j] >= table[i][j + 1]) {
      push('out', a[i]);
      i += 1;
    } else {
      push('in', b[j]);
      j += 1;
    }
  }
  if (i < a.length) push('out', a.slice(i).join(''));
  if (j < b.length) push('in', b.slice(j).join(''));
  return parts;
}
const keptOf = (parts: Part[]) => parts.reduce((sum, part) => sum + (part.kind === 'same' ? Array.from(part.text).length : 0), 0);

const OUT = 'text-muted line-through';
const IN = 'rounded-sm bg-mint/25 no-underline';

/** The pieces a rendered message is compared by: a paragraph, a list line, a table row, a code block, a heading. */
const PIECES = 'p, li, tr, pre, h1, h2, h3, h4, h5, h6';
const piecesOf = (root: Element) => Array.from(root.querySelectorAll<HTMLElement>(PIECES)).filter((each) => each.querySelector(PIECES) === null);
const wording = (el: Element) => (el.textContent ?? '').replace(/\s+/g, ' ').trim();
const keyOf = (el: Element) => `${el.tagName}|${wording(el)}`;
/** A list line's tick box, as the read-only renderer draws it: a glyph in a span of its own. */
const BOX = /^[☑☐]\s*/;
const unboxed = (text: string) => text.replace(BOX, '');

/** Marks, inside the rendered piece `now`, what its wording changed against `was`: the letters, in place. */
function markInside(now: HTMLElement, was: string): number {
  const parts = diff(was, now.textContent ?? '');
  // In the new wording's own positions: what came in spans letters, what went out stands at a point.
  const walker = document.createTreeWalker(now, NodeFilter.SHOW_TEXT);
  const nodes: { node: Text; from: number; to: number }[] = [];
  let length = 0;
  for (let node = walker.nextNode() as Text | null; node; node = walker.nextNode() as Text | null) {
    nodes.push({ node, from: length, to: length + node.data.length });
    length += node.data.length;
  }
  let at = 0;
  const changes: { from: number; to: number; out?: string }[] = [];
  for (const part of parts) {
    if (part.kind === 'out') changes.push({ from: at, to: at, out: part.text });
    else {
      if (part.kind === 'in') changes.push({ from: at, to: at + part.text.length });
      at += part.text.length;
    }
  }
  // From the end, so that the positions before a change stay true.
  for (const change of changes.reverse()) {
    if (change.out !== undefined) {
      const home = nodes.find((each) => change.from > each.from && change.from <= each.to) ?? nodes.find((each) => change.from >= each.from && change.from <= each.to);
      if (!home) continue;
      const rest = home.node.splitText(change.from - home.from);
      const gone = document.createElement('del');
      gone.className = OUT;
      gone.textContent = change.out;
      rest.parentNode?.insertBefore(gone, rest);
      continue;
    }
    for (const each of nodes) {
      const from = Math.max(change.from, each.from);
      const to = Math.min(change.to, each.to);
      if (from >= to) continue;
      const tail = each.node.splitText(from - each.from);
      tail.splitText(to - from);
      const come = document.createElement('ins');
      come.className = IN;
      tail.parentNode?.insertBefore(come, tail);
      come.appendChild(tail);
    }
  }
  return keptOf(parts);
}

/** A whole piece that came in, or went out. A table row is marked cell by cell, a code block keeps its frame. */
function markWhole(piece: HTMLElement, kind: 'in' | 'out') {
  const targets = piece.tagName === 'TR' ? Array.from(piece.children) : [piece];
  for (const target of targets) {
    if (kind === 'out') target.classList.add('text-muted', 'line-through');
    else if (piece.tagName === 'PRE') (target as HTMLElement).style.background = 'color-mix(in srgb, var(--color-mint) 22%, transparent)';
    else target.classList.add('rounded-sm', 'bg-mint/25');
  }
  piece.dataset.changedPiece = kind;
}

/**
 * Draws the rendered `now` into `into`, marked against the rendered `was`. Returns whether the version was
 * written anew (too little of the old words left to mark letter by letter), and its first change.
 */
function drawVersion(into: HTMLElement, now: HTMLElement, was: HTMLElement | null): { anew: boolean; first: HTMLElement | null } {
  const fresh = now.cloneNode(true) as HTMLElement;
  into.replaceChildren(...Array.from(fresh.childNodes));
  if (!was) return { anew: false, first: null };
  const before = piecesOf(was);
  const after = piecesOf(into);
  const total = Math.max(
    before.reduce((sum, each) => sum + wording(each).length, 0),
    after.reduce((sum, each) => sum + wording(each).length, 0),
    1,
  );
  // The pieces both versions share, in order.
  const a = before.map(keyOf);
  const b = after.map(keyOf);
  const table = Array.from({ length: a.length + 1 }, () => new Uint16Array(b.length + 1));
  for (let i = a.length - 1; i >= 0; i -= 1) {
    for (let j = b.length - 1; j >= 0; j -= 1) table[i][j] = a[i] === b[j] ? table[i + 1][j + 1] + 1 : Math.max(table[i + 1][j], table[i][j + 1]);
  }
  let kept = 0;
  const gaps: { was: HTMLElement[]; now: HTMLElement[]; next: HTMLElement | null }[] = [];
  let gap: { was: HTMLElement[]; now: HTMLElement[]; next: HTMLElement | null } = { was: [], now: [], next: null };
  let i = 0;
  let j = 0;
  while (i < a.length || j < b.length) {
    if (i < a.length && j < b.length && a[i] === b[j]) {
      kept += wording(after[j]).length;
      gap.next = after[j];
      gaps.push(gap);
      gap = { was: [], now: [], next: null };
      i += 1;
      j += 1;
    } else if (j >= b.length || (i < a.length && table[i + 1][j] >= table[i][j + 1])) {
      gap.was.push(before[i]);
      i += 1;
    } else {
      gap.now.push(after[j]);
      j += 1;
    }
  }
  gaps.push(gap);
  const undo: (() => void)[] = [];
  for (const each of gaps) {
    const pairs = Math.min(each.was.length, each.now.length);
    for (let index = 0; index < Math.max(each.was.length, each.now.length); index += 1) {
      const old = each.was[index];
      const piece = each.now[index];
      const alike = old && piece && index < pairs && old.tagName === piece.tagName;
      if (alike && BOX.test(wording(piece)) && unboxed(wording(old)) === unboxed(wording(piece))) {
        // The same words, ticked or unticked: the box is what changed, and only the new box is shown.
        const tick = piece.querySelector<HTMLElement>('span[aria-hidden="true"]');
        kept += wording(piece).length;
        if (tick) {
          tick.classList.add('rounded-sm', 'bg-mint/25');
          tick.dataset.changedPiece = 'in';
        }
        continue;
      }
      if (alike && keptOf(diff(wording(old), wording(piece))) * 2 >= Math.min(wording(old).length, wording(piece).length)) {
        kept += markInside(piece, old.textContent ?? '');
        piece.dataset.changedPiece = 'in';
        continue;
      }
      if (piece) markWhole(piece, 'in');
      if (old) {
        // What went out stands where it stood: before the piece that follows it, among its own kind.
        const gone = old.cloneNode(true) as HTMLElement;
        markWhole(gone, 'out');
        const anchor = piece ?? each.next;
        const home = anchor && anchor.tagName === gone.tagName ? anchor : null;
        if (home) home.parentNode?.insertBefore(gone, home);
        else if (gone.tagName !== 'LI' && gone.tagName !== 'TR') {
          // Among the message's own blocks, before the block that follows it.
          const blocks = into.querySelector('.vr-markdown') ?? into;
          const top = anchor ? (Array.from(blocks.children).find((child) => child.contains(anchor)) ?? null) : null;
          blocks.insertBefore(gone, top);
        } else continue;
        undo.push(() => gone.remove());
      }
    }
  }
  if (kept * 10 < total * 3) {
    // Written anew: every line struck and every line mint says nothing. The version stands plain.
    const plain = now.cloneNode(true) as HTMLElement;
    into.replaceChildren(...Array.from(plain.childNodes));
    return { anew: true, first: null };
  }
  return { anew: false, first: into.querySelector<HTMLElement>('ins, del, [data-changed-piece]') };
}

// ----- The sheet -----

const clock = (iso: string) => {
  const d = new Date(iso);
  const p = (n: number) => String(n).padStart(2, '0');
  const time = `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  const today = new Date();
  const sameDay = d.getFullYear() === today.getFullYear() && d.getMonth() === today.getMonth() && d.getDate() === today.getDate();
  return sameDay ? time : `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${time}`;
};

/** A version's buttons, as they were offered: inert here. */
function Buttons({ now, was }: { now: string[]; was: string[] | null }) {
  const gone = (was ?? []).filter((each) => !now.includes(each));
  if (now.length + gone.length === 0) return null;
  return (
    <div className="mt-3 flex flex-wrap gap-1.5">
      {now.map((each) => (
        <span key={each} className={`rounded-full border border-edge px-3 py-1 text-xs text-foreground ${was && !was.includes(each) ? 'bg-mint/25' : ''}`}>
          {each}
        </span>
      ))}
      {gone.map((each) => (
        <span key={each} className="rounded-full border border-edge px-3 py-1 text-xs text-muted line-through">
          {each}
        </span>
      ))}
    </div>
  );
}

function HistorySheet() {
  const state = useSyncExternalStore(lab.subscribe, lab.get);
  const id = state.open;
  const versions = id ? (state.versions[id] ?? null) : null;
  const count = versions?.length ?? 0;
  // Which version stands in the sheet, and how many there were when he last stood on the newest.
  const [at, setAt] = useState(0);
  const [known, setKnown] = useState(0);
  const [anew, setAnew] = useState(false);
  const [floor, setFloor] = useState(0);
  const [opened, setOpened] = useState<string | null>(null);
  if (id !== opened) {
    setOpened(id);
    if (id) {
      setAt(count - 1);
      setKnown(count);
      setFloor(0);
    }
  }
  const go = useCallback(
    (next: number) => {
      const to = Math.max(0, Math.min(count - 1, next));
      setAt(to);
      if (to === count - 1) setKnown(count);
    },
    [count],
  );
  const shown = versions ? versions[Math.min(at, count - 1)] : null;
  const before = versions && at > 0 ? versions[at - 1] : null;

  const was = useRef<HTMLDivElement>(null);
  const now = useRef<HTMLDivElement>(null);
  // The dialog puts its inside on the page a moment after it opens: the drawing waits for the element.
  const [page, setPage] = useState<HTMLDivElement | null>(null);
  const body = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (!shown || !now.current || !page) return;
    const draw = () => {
      if (!now.current || !page.isConnected) return;
      const result = drawVersion(page, now.current, before ? was.current : null);
      setAnew(result.anew);
      const scroller = body.current;
      if (!scroller) return;
      // The sheet never gets shorter while he goes through the versions: nothing jumps under the finger.
      setFloor((had) => Math.max(had, Math.min(scroller.scrollHeight, scroller.clientHeight)));
      // It opens where the change is.
      const first = result.first;
      if (!first) scroller.scrollTop = 0;
      else {
        const top = first.getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop;
        if (top < scroller.scrollTop || top > scroller.scrollTop + scroller.clientHeight - 48) scroller.scrollTop = Math.max(0, top - scroller.clientHeight / 3);
      }
    };
    draw();
    // The renderer may finish a code block a moment later.
    const observer = new MutationObserver(draw);
    observer.observe(now.current, { childList: true, subtree: true, characterData: true });
    if (was.current) observer.observe(was.current, { childList: true, subtree: true, characterData: true });
    return () => observer.disconnect();
  }, [shown, before, page]);

  // A swipe goes through time: towards the right, the version before.
  const touch = useRef<{ x: number; y: number } | null>(null);
  const scrub = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.type === 'pointermove' && event.buttons === 0 && event.pointerType === 'mouse') return;
    const rail = event.currentTarget.getBoundingClientRect();
    go(Math.floor(((event.clientX - rail.left) / rail.width) * count));
  };
  useEffect(() => {
    if (!id) return;
    const key = (event: KeyboardEvent) => {
      if (event.key === 'ArrowLeft') go(at - 1);
      if (event.key === 'ArrowRight') go(at + 1);
    };
    window.addEventListener('keydown', key);
    return () => window.removeEventListener('keydown', key);
  }, [id, at, go]);

  const arrow = 'grid size-11 shrink-0 place-items-center rounded-full text-foreground disabled:text-muted disabled:opacity-40';
  return (
    <Dialog open={Boolean(id && versions)} onOpenChange={(open) => (!open && id ? lab.toggleOpen(id) : undefined)}>
      <DialogContent mobileSheetHeight="content" closeLabel={WORD.close} aria-describedby={undefined} className="flex flex-col gap-3 overflow-hidden md:max-w-xl" data-history-sheet="">
        <DialogHeader>
          <DialogTitle asChild>
            <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1 pr-8 text-sm" data-history-head="">
              <span className="font-semibold tabular-nums text-foreground">{WORD.of(Math.min(at, count - 1) + 1, count)}</span>
              {shown ? <span className="text-xs font-normal tabular-nums text-muted">{clock(shown.at)}</span> : null}
              {anew ? <span className="text-xs font-normal text-muted">{WORD.anew}</span> : null}
            </div>
          </DialogTitle>
        </DialogHeader>
        <div
          ref={body}
          data-history-body=""
          className="min-h-0 flex-1 overflow-y-auto overscroll-contain"
          style={{ minHeight: floor || undefined }}
          onTouchStart={(event) => {
            touch.current = { x: event.touches[0].clientX, y: event.touches[0].clientY };
          }}
          onTouchEnd={(event) => {
            const from = touch.current;
            touch.current = null;
            if (!from) return;
            const dx = event.changedTouches[0].clientX - from.x;
            const dy = event.changedTouches[0].clientY - from.y;
            if (Math.abs(dx) > 56 && Math.abs(dx) > Math.abs(dy) * 2) go(at + (dx > 0 ? -1 : 1));
          }}
        >
          {/* The renderer's own output, kept out of sight: the page below is drawn from it, with the marks. */}
          <div hidden>
            <div ref={now}>{shown ? <Markdown content={shown.text} interactive={false} /> : null}</div>
            <div ref={was}>{before ? <Markdown content={before.text} interactive={false} /> : null}</div>
          </div>
          <div ref={setPage} className="text-sm leading-relaxed [&_pre]:max-w-full [&_pre]:overflow-x-auto [&_table]:w-full" />
          {shown ? <Buttons now={shown.buttons ?? []} was={before ? (before.buttons ?? []) : null} /> : null}
        </div>
        <div className="-mx-2 -mb-2 flex items-center gap-1" data-sheet-no-drag="">
          <button type="button" className={arrow} aria-label={WORD.older} data-history-older="" disabled={at <= 0} onClick={() => go(at - 1)}>
            <ChevronLeft className="size-5" aria-hidden="true" />
          </button>
          <div
            role="slider"
            tabIndex={0}
            aria-label={WORD.of(at + 1, count)}
            aria-valuemin={1}
            aria-valuemax={count}
            aria-valuenow={at + 1}
            data-history-track=""
            className="flex h-11 min-w-0 flex-1 touch-none items-center gap-0.5"
            onPointerDown={(event) => {
              event.currentTarget.setPointerCapture(event.pointerId);
              scrub(event);
            }}
            onPointerMove={(event) => (event.currentTarget.hasPointerCapture(event.pointerId) ? scrub(event) : undefined)}
          >
            {Array.from({ length: count }, (_, index) => (
              <span
                key={index}
                className={`h-1 min-w-0 flex-1 rounded-full ${index === at ? 'bg-foreground' : index >= known ? 'bg-mint' : 'bg-border-strong'}`}
              />
            ))}
          </div>
          <button type="button" className={`${arrow} relative`} aria-label={WORD.newer} data-history-newer="" disabled={at >= count - 1} onClick={() => go(at + 1)}>
            <ChevronRight className="size-5" aria-hidden="true" />
            {known < count ? <span className="absolute right-2 top-2 size-1.5 rounded-full bg-mint" aria-hidden="true" /> : null}
          </button>
        </div>
      </DialogContent>
    </Dialog>
  );
}

// ----- The mark on a partner's row -----

function partsOf(root: HTMLElement, id: string) {
  const row = root.querySelector<HTMLElement>(`[data-message-id="${CSS.escape(id)}"]`);
  const column = row?.firstElementChild as HTMLElement | null | undefined;
  const bubble = column?.querySelector<HTMLElement>(':scope > [data-message-bubble]');
  if (!column || !bubble) return null;
  const time = Array.from(column.children).find((each) => each.tagName === 'SPAN' && each.className.includes('font-mono')) as HTMLElement | undefined;
  return { column, bubble, time: time ?? null };
}

function apply(root: HTMLElement, state: LabState) {
  for (const each of state.messages as WorkbenchMessage[]) {
    if (each.author === 'user') continue;
    const versions = state.versions[each.id];
    const rewritten = (versions?.length ?? 0) > 1;
    if (!rewritten && each.edited !== true) continue;
    const parts = partsOf(root, each.id);
    if (!parts) continue;
    const { column, bubble, time } = parts;
    column.style.position = 'relative';
    // The shipped rule decides whether the change is news to him; here it only changes where that is said.
    const fresh = rewritten && bubble.querySelector('[data-since-line]') !== null;
    let mark = column.querySelector<HTMLElement>(':scope > [data-changed-mark]');
    if (!mark) {
      // Rewritten: a way in, a target of 44 px lying over the line. Edited in the context page: a statement.
      mark = document.createElement(rewritten ? 'button' : 'span');
      mark.dataset.changedMark = state.cases[each.id] ?? '';
      mark.className = rewritten
        ? 'absolute left-0 z-10 flex h-11 min-w-11 items-center whitespace-nowrap px-1 text-[11px] font-medium leading-none'
        : 'pointer-events-none absolute left-0 flex h-11 items-center whitespace-nowrap px-1 text-[11px] leading-none text-muted';
      if (rewritten) {
        (mark as HTMLButtonElement).type = 'button';
        mark.setAttribute('aria-haspopup', 'dialog');
        const id = each.id;
        mark.addEventListener('click', () => lab.toggleOpen(id));
      }
      column.appendChild(mark);
    }
    const look = `${fresh ? 'fresh' : 'quiet'}`;
    if (mark.dataset.look !== look) {
      mark.dataset.look = look;
      if (rewritten) {
        mark.classList.toggle('text-mint-ink', fresh);
        mark.classList.toggle('text-foreground/80', !fresh);
      }
      mark.innerHTML = `<span class="flex items-center gap-1">${fresh ? '<span class="size-1.5 shrink-0 rounded-full bg-mint" aria-hidden="true"></span>' : ''}${PENCIL}<span>${rewritten ? WORD.rewritten : WORD.edited}</span></span>`;
    }
    if (time) {
      // The time stands after what is drawn of the mark (the target may be wider).
      const drawn = mark.firstElementChild as HTMLElement | null;
      const room = drawn ? `${drawn.offsetWidth + 10}px` : '';
      if (time.style.paddingLeft !== room) time.style.paddingLeft = room;
      mark.style.top = `${time.offsetTop + time.offsetHeight / 2 - 22}px`;
    } else {
      mark.style.top = `${bubble.offsetTop + bubble.offsetHeight - 10}px`;
    }
  }
}

/** Inside the lab's room: the mark on the partner's changed messages, and the sheet a tap on it opens. */
export function ChangedLayer() {
  const anchor = useRef<HTMLSpanElement>(null);
  useLayoutEffect(() => {
    const root = anchor.current?.closest<HTMLElement>('[data-seen-room]');
    if (!root) return;
    let working = false;
    const observer = new MutationObserver(() => sync());
    const sync = () => {
      if (working) return;
      working = true;
      observer.disconnect();
      try {
        apply(root, lab.get());
      } finally {
        observer.observe(root, { childList: true, subtree: true });
        working = false;
      }
    };
    sync();
    const stop = lab.subscribe(sync);
    window.addEventListener('resize', sync);
    return () => {
      observer.disconnect();
      stop();
      window.removeEventListener('resize', sync);
    };
  }, []);
  return (
    <>
      <span ref={anchor} hidden />
      <style>{`
        [data-seen-room] :not([data-message-withdrawn]) > [data-transcript-head] [data-head-stamp] { display: none; }
        [data-seen-room] [data-message-bubble] { position: relative; }
        [data-seen-room] [data-since-line] { position: absolute; bottom: 0; opacity: 0; pointer-events: none; }
        [data-seen-room] [data-transcript-head] [data-message-edited] { display: none; }
        [data-seen-room] [data-message-edited] { display: inline-flex; align-items: center; gap: 4px; border: 0; background: none; padding: 0; color: var(--color-muted); font-size: 11px; font-weight: 400; line-height: 1; }
        [data-seen-room] [data-message-edited]::before { content: ''; width: 12px; height: 12px; background: currentColor; -webkit-mask: url("${PENCIL_URL}") center / contain no-repeat; mask: url("${PENCIL_URL}") center / contain no-repeat; }
      `}</style>
      <HistorySheet />
    </>
  );
}

/** The strip above the page: to each kind of changed message, and the partner rewriting its last one. */
export function ChangedStrip({ own, cases }: { own: string; cases: { key: string; label: string }[] }) {
  useSyncExternalStore(lab.subscribe, lab.get);
  const dark = new URLSearchParams(window.location.search).get('theme') === 'dark';
  const can = lab.canRewrite();
  return (
    <div data-agent-hidden="" className="flex shrink-0 flex-col gap-1.5 border-b border-border bg-background px-2 py-1.5">
      <div className="flex items-center gap-1 overflow-x-auto [scrollbar-width:none]">
        {cases.map((each) => (
          <button
            key={each.key}
            type="button"
            className={chip(false)}
            onClick={() => document.querySelector(`[data-changed-mark="${each.key}"]`)?.closest('[data-message-id]')?.scrollIntoView({ block: 'center' })}
          >
            {each.label}
          </button>
        ))}
        <button
          type="button"
          className={`${chip(false)} ml-auto`}
          onClick={() => {
            const query = new URLSearchParams(window.location.search);
            query.set('theme', dark ? 'light' : 'dark');
            window.location.search = `?${query.toString()}`;
          }}
        >
          {dark ? '浅色' : '深色'}
        </button>
      </div>
      <div className="flex items-center gap-1 overflow-x-auto [scrollbar-width:none]">
        <button type="button" disabled={!can} className={`${chip(false)} disabled:opacity-40`} onClick={() => lab.rewrite()}>
          它改一次
        </button>
        <button
          type="button"
          disabled={!can}
          className={`${chip(false)} disabled:opacity-40`}
          onClick={() => {
            for (let index = 0; index < 5; index += 1) window.setTimeout(() => lab.rewrite(), index * 2000);
          }}
        >
          连改五次
        </button>
        <button type="button" disabled={!can} className={`${chip(false)} disabled:opacity-40`} onClick={() => window.setTimeout(() => lab.rewrite(), 5000)}>
          5 秒后改
        </button>
        <span className="mx-1 h-3 w-px shrink-0 bg-border" />
        <button type="button" className={chip(false)} onClick={() => lab.say(own)}>
          我发一条
        </button>
      </div>
    </div>
  );
}
