// SCRATCH, a prototype to try with a finger (never merged). The mark of a changed message, on the shipped
// chat page. Today the stamp 「15:42 改写」 stands after the partner's name, in the name's own grey. Three
// other places for it, each put onto the page from outside (nothing in src/ is touched):
//   line    in the line under the bubble, before the time: a pencil and the word; the time follows it
//   edge    no word: the edge of an older page shows under the bubble's lower rim
//   pencil  the pencil alone, in the same place as `line`
// The rule they try: the head says WHO speaks; the line under the bubble says what is true of THIS message.
// One tap opens the same state in all three: old and new words in place, in the bubble. The line 「你上次看过
// 之后改写过」 is the same mark in mint (the unread vocabulary), and a message edited in the context page
// takes the same form with its own word, so that there is one system.
import { useLayoutEffect, useRef, useSyncExternalStore } from 'react';

import type { WorkbenchMessage } from '@/context/ApiContext';

import { type ChangedVariant, chip, lab, type LabState, type Version } from './seen-lab';

export const CHANGED_VARIANTS: { id: ChangedVariant; label: string }[] = [
  { id: 'today', label: '今天' },
  { id: 'line', label: 'A 一行字' },
  { id: 'edge', label: 'B 页边' },
  { id: 'pencil', label: 'C 只有笔' },
];

const WORD = { rewritten: '改过', edited: '已编辑', times: (n: number) => `改过 ${n} 次` };
const PENCIL =
  '<svg viewBox="0 0 24 24" class="size-3 shrink-0" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 20h9" /><path d="M16.4 3.6a2 2 0 0 1 2.8 2.8L7.5 18.1 3.5 19l.9-4L16.4 3.6z" /></svg>';

const PENCIL_URL = `data:image/svg+xml;utf8,${encodeURIComponent(
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="black" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.4 3.6a2 2 0 0 1 2.8 2.8L7.5 18.1 3.5 19l.9-4L16.4 3.6z"/></svg>',
)}`;

// ----- Old and new words, in place -----

/** The longest run both wordings share, letter by letter: what was taken out, what stayed, what came in. */
function diff(before: string, after: string): { kind: 'same' | 'out' | 'in'; text: string }[] {
  const a = Array.from(before);
  const b = Array.from(after);
  const table = Array.from({ length: a.length + 1 }, () => new Uint16Array(b.length + 1));
  for (let i = a.length - 1; i >= 0; i -= 1) {
    for (let j = b.length - 1; j >= 0; j -= 1) table[i][j] = a[i] === b[j] ? table[i + 1][j + 1] + 1 : Math.max(table[i + 1][j], table[i][j + 1]);
  }
  const parts: { kind: 'same' | 'out' | 'in'; text: string }[] = [];
  const push = (kind: 'same' | 'out' | 'in', text: string) => {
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

function drawDiff(bubble: HTMLElement, versions: Version[]) {
  let box = bubble.querySelector<HTMLElement>(':scope > [data-changed-diff]');
  const key = `${versions.length}:${versions[versions.length - 1].text}`;
  if (box?.dataset.changedDiff === key) return;
  if (!box) {
    box = document.createElement('div');
    bubble.appendChild(box);
  }
  box.dataset.changedDiff = key;
  box.className = 'whitespace-pre-wrap break-words';
  box.replaceChildren(
    ...diff(versions[versions.length - 2].text, versions[versions.length - 1].text).map((part) => {
      const span = document.createElement(part.kind === 'out' ? 'del' : part.kind === 'in' ? 'ins' : 'span');
      span.textContent = part.text;
      // Taken out: struck and quiet. Come in: on a mint ground, no underline.
      if (part.kind === 'out') span.className = 'text-muted line-through';
      if (part.kind === 'in') span.className = 'rounded-sm bg-mint/25 no-underline';
      return span;
    }),
  );
}

// ----- Where a mark stands on a partner's row -----

interface Parts {
  column: HTMLElement;
  bubble: HTMLElement;
  time: HTMLElement | null;
}
function partsOf(root: HTMLElement, id: string): Parts | null {
  const row = root.querySelector<HTMLElement>(`[data-message-id="${CSS.escape(id)}"]`);
  const column = row?.firstElementChild as HTMLElement | null | undefined;
  const bubble = column?.querySelector<HTMLElement>(':scope > [data-message-bubble]');
  if (!column || !bubble) return null;
  const time = Array.from(column.children).find((each) => each.tagName === 'SPAN' && each.className.includes('font-mono')) as HTMLElement | undefined;
  return { column, bubble, time: time ?? null };
}
const clock = (iso: string) => {
  const d = new Date(iso);
  const p = (n: number) => String(n).padStart(2, '0');
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
};

interface Fact {
  id: string;
  versions: Version[];
  /** Edited by a person in the context page, not rewritten by the partner. */
  edited: boolean;
}

function clear(root: HTMLElement) {
  for (const el of root.querySelectorAll('[data-changed-mark], [data-changed-edge], [data-changed-diff]')) el.remove();
  for (const el of root.querySelectorAll<HTMLElement>('[data-changed-open]')) delete el.dataset.changedOpen;
  for (const el of root.querySelectorAll<HTMLElement>('[data-changed-pad]')) {
    el.style.paddingLeft = '';
    el.style.visibility = '';
    el.style.marginTop = '';
    delete el.dataset.changedPad;
  }
}

function apply(root: HTMLElement, state: LabState) {
  if (root.dataset.changed !== state.changed) {
    clear(root);
    root.dataset.changed = state.changed;
  }
  if (state.changed === 'today') return;
  const facts: Fact[] = state.messages
    .filter((each: WorkbenchMessage) => each.author !== 'user' && (state.versions[each.id]?.length ?? 0) > 1)
    .map((each) => ({ id: each.id, versions: state.versions[each.id], edited: each.edited === true }));
  for (const fact of facts) {
    const parts = partsOf(root, fact.id);
    if (!parts) continue;
    const { column, bubble, time } = parts;
    column.style.position = 'relative';
    const open = state.open === fact.id;
    // The shipped rule decides whether the change is news to him; here it only changes where that is said.
    const fresh = !open && bubble.querySelector('[data-since-line]') !== null;

    // Old and new in place.
    if (open) {
      bubble.dataset.changedOpen = '';
      drawDiff(bubble, fact.versions);
    } else if (bubble.dataset.changedOpen !== undefined) {
      delete bubble.dataset.changedOpen;
      bubble.querySelector(':scope > [data-changed-diff]')?.remove();
    }

    // The mark in the line under the bubble: always in `line` and `pencil`; in `edge` only while open.
    const inLine = state.changed !== 'edge' || open;
    let mark = column.querySelector<HTMLButtonElement>(':scope > [data-changed-mark]');
    if (!inLine) {
      mark?.remove();
      mark = null;
    } else {
      if (!mark) {
        mark = document.createElement('button');
        mark.type = 'button';
        mark.dataset.changedMark = '';
        // A target of 44 px that makes the line no taller: it lies over the line, centred on it.
        mark.className = 'absolute left-0 z-10 flex h-11 min-w-11 items-center whitespace-nowrap px-1 text-[11px] font-medium leading-none';
        const id = fact.id;
        mark.addEventListener('click', () => lab.toggleOpen(id));
        column.appendChild(mark);
      }
      const word = fact.edited ? WORD.edited : WORD.rewritten;
      const last = fact.versions[fact.versions.length - 1];
      const text = open
        ? `${fact.edited ? WORD.edited : WORD.times(fact.versions.length - 1)} · ${clock(last.at)}`
        : state.changed === 'pencil'
          ? ''
          : word;
      const look = `${fresh ? 'fresh' : 'quiet'}|${text}`;
      if (mark.dataset.look !== look) {
        mark.dataset.look = look;
        mark.setAttribute('aria-label', open ? text : fact.edited ? WORD.edited : WORD.rewritten);
        mark.setAttribute('aria-expanded', String(open));
        mark.classList.toggle('text-mint-ink', fresh);
        mark.classList.toggle('text-foreground/80', !fresh);
        mark.innerHTML = `<span class="flex items-center gap-1">${fresh ? '<span class="size-1.5 shrink-0 rounded-full bg-mint" aria-hidden="true"></span>' : ''}${PENCIL}${text ? `<span>${text}</span>` : ''}</span>`;
      }
    }
    if (time) {
      // The time follows the mark; while the words stand open the line says when they were changed instead.
      // The target may be wider than what is drawn in it: the time stands after the drawing.
      const drawn = mark?.firstElementChild as HTMLElement | null | undefined;
      const room = drawn ? `${drawn.offsetWidth + 10}px` : '';
      if (time.style.paddingLeft !== room) time.style.paddingLeft = room;
      time.style.visibility = open ? 'hidden' : '';
      // Under a page's edge the line stands a little lower.
      time.style.marginTop = state.changed === 'edge' ? '5px' : '';
      time.dataset.changedPad = '';
      if (mark) mark.style.top = `${time.offsetTop + time.offsetHeight / 2 - 22}px`;
    } else if (mark) {
      mark.style.top = `${bubble.offsetTop + bubble.offsetHeight - 10}px`;
    }

    // The edge of an older page under the bubble's lower rim: one, however many changes.
    let edge = column.querySelector<HTMLButtonElement>(':scope > [data-changed-edge]');
    if (state.changed !== 'edge') {
      edge?.remove();
    } else {
      if (!edge) {
        edge = document.createElement('button');
        edge.type = 'button';
        edge.dataset.changedEdge = '';
        edge.setAttribute('aria-label', fact.edited ? WORD.edited : WORD.rewritten);
        // The target reaches above and below the edge; the sheet itself is its lowest 5 px.
        edge.className = 'absolute z-10 block h-11';
        const sheet = document.createElement('span');
        sheet.className = 'pointer-events-none absolute inset-x-2 bottom-4 block h-8 border';
        edge.appendChild(sheet);
        const id = fact.id;
        edge.addEventListener('click', () => lab.toggleOpen(id));
        column.appendChild(edge);
      }
      const sheet = edge.firstElementChild as HTMLElement;
      const radius = getComputedStyle(bubble).borderBottomLeftRadius;
      sheet.style.borderRadius = `0 0 ${radius} ${radius}`;
      sheet.style.clipPath = 'inset(calc(100% - 5px) 0 0 0)';
      sheet.classList.toggle('border-mint', fresh);
      sheet.classList.toggle('bg-mint/30', fresh);
      sheet.classList.toggle('border-mint/40', !fresh);
      sheet.classList.toggle('bg-mint/10', !fresh);
      edge.style.left = `${bubble.offsetLeft}px`;
      edge.style.width = `${bubble.offsetWidth}px`;
      // The sheet's lower rim lies 5 px under the bubble's.
      edge.style.top = `${bubble.offsetTop + bubble.offsetHeight + 5 + 16 - 44}px`;
    }
  }
}

/** Inside the lab's room: puts the mark onto the partner's changed messages, after every change. */
export function ChangedLayer() {
  const anchor = useRef<HTMLSpanElement>(null);
  const state = useSyncExternalStore(lab.subscribe, lab.get);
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
      {state.changed === 'today' ? null : (
        <style>{`
          [data-seen-room] [data-head-stamp] { display: none; }
          [data-seen-room] [data-message-bubble] { position: relative; }
          [data-seen-room] [data-since-line] { position: absolute; bottom: 0; opacity: 0; pointer-events: none; }
          [data-seen-room] [data-changed-open] > :not([data-changed-diff]):not([data-since-line]) { display: none; }
          [data-seen-room] [data-transcript-head] [data-message-edited] { display: none; }
          [data-seen-room] [data-message-edited] { display: inline-flex; align-items: center; gap: 4px; border: 0; background: none; padding: 0; color: var(--color-foreground); font-size: 11px; font-weight: 500; line-height: 1; opacity: 0.8; }
          [data-seen-room] [data-message-edited]::before { content: ''; width: 12px; height: 12px; background: currentColor; -webkit-mask: url("${PENCIL_URL}") center / contain no-repeat; mask: url("${PENCIL_URL}") center / contain no-repeat; }
        `}</style>
      )}
    </>
  );
}

/** The strip above the page when the changed mark is what is tried. */
export function ChangedStrip({ own }: { own: string }) {
  const state = useSyncExternalStore(lab.subscribe, lab.get);
  const dark = new URLSearchParams(window.location.search).get('theme') === 'dark';
  const can = lab.canRewrite();
  const remember = (key: string, value: string) => {
    const query = new URLSearchParams(window.location.search);
    query.set(key, value);
    window.history.replaceState(null, '', `?${query.toString()}`);
  };
  return (
    <div data-agent-hidden="" className="flex shrink-0 flex-col gap-1.5 border-b border-border bg-background px-2 py-1.5">
      <div className="flex items-center gap-1 overflow-x-auto [scrollbar-width:none]">
        {CHANGED_VARIANTS.map((each) => (
          <button
            key={each.id}
            type="button"
            className={chip(state.changed === each.id)}
            onClick={() => {
              lab.setChanged(each.id);
              remember('c', each.id);
            }}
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
        <span className="mx-1 h-3 w-px shrink-0 bg-border" />
        <button type="button" className={chip(false)} onClick={() => lab.say(own)}>
          我发一条
        </button>
      </div>
    </div>
  );
}
