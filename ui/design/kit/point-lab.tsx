// SCRATCH, a prototype to try with a finger (never merged). ONE THING on the shipped chat page: an action
// that points at one message. Three forms of it, and one place on the bubble for the first two:
//   seen        the eyes on his last seen message (the owner chose them on 2026-12-26). They say "received",
//               an event: from the animated set they play once (two seconds, they look about) and stand; the
//               drawn pair (on a switch) opens, rolls for a moment and rests. The partner answers: they slide
//               to where its face appears and become it. It only reacts: they turn into that emoji where they
//               are. It does nothing: they stay.
//   reactions   an emoji on a message, his or the partner's (or another reader's): the same small pill on the
//               bubble's inner top corner, straddling its edge, where the eyes stand. Every emoji stands on
//               the plain pill, his own too, with a count when there are more; a second tap takes his back.
//               One set of drawings (animated Noto Emoji): a reaction plays once when it is put there, then
//               stands still as the same drawing; one the set has no file for stays the system's glyph.
//   quotes      a message that answers another one carries it: the quoted words at the top of its bubble,
//               quiet, over a hairline. Shown when something stands between the two, or when words were
//               picked. A tap goes to the quoted message, the words light up once, and a round button
//               beside "to the latest" takes him back to where he was.
//   on words    his emoji on SOME WORDS of a message (the owner, 2026-12-27): he selects them, the menu comes,
//               he taps an emoji. The words get a pale mint line under them, and the emoji stands either in
//               the line right after them, or on a small chip on the bubble's inner edge beside their line
//               (two forms, on a switch). The corner stays the whole message's place.
// How he does it: the shipped selection bar (long press, then a bar) gets a row of emojis above its actions
// (an emoji there goes on the selected words) and its 引用 puts the quote into the box instead of pasting
// text; a plain tap on a bubble brings the same two rows for the whole message, nothing selected; with a
// mouse two small buttons stand beside the bubble under the pointer.
// Everything is put on from outside; nothing in src/ is touched.
import { useEffect, useLayoutEffect, useRef, useSyncExternalStore } from 'react';
// The player as a file of its own, put on the page at first use.
import playerUrl from '../vendor/lottie_light.min.js?url';
import { createPortal } from 'react-dom';
import { createRoot } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { useLocation, useNavigate } from 'react-router-dom';
import { Copy, Quote as QuoteMark, SmilePlus, TextQuote, Undo2, X } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import BotEmojiCatalog from '@/components/workbench/bots/BotEmojiCatalog';
import type { WorkbenchMessage } from '@/context/ApiContext';
import type { BotAvatar as BotAvatarSpec } from '@/lib/bots';

import { after, chip, lab, type LabState, play, type Quote, type Reaction, type WordMark } from './seen-lab';

const WORD = { quote: '引用', copy: '复制', more: '更多表情', picture: '图片', file: '文件', withdrawn: '已撤回', back: '回到刚才', seen: '已看到', close: '关闭', drop: '不引用了' };
/** The emojis at hand. The eyes are not among them: they mean "it has seen this", and only that. */
const QUICK = ['👍', '❤️', '😂', '🎉', '✅'];
const ICON = {
  quote: renderToStaticMarkup(<TextQuote className="size-3.5 shrink-0" aria-hidden="true" />),
  // On a bubble and above the box a quote wears quote marks; 引用 in the bar keeps the shipped glyph.
  quoteSmall: renderToStaticMarkup(<QuoteMark className="mt-1 size-3 shrink-0" aria-hidden="true" />),
  quoteDraft: renderToStaticMarkup(<QuoteMark className="size-3.5 shrink-0" aria-hidden="true" />),
  react: renderToStaticMarkup(<SmilePlus className="size-4 shrink-0" aria-hidden="true" />),
  close: renderToStaticMarkup(<X className="size-3.5 shrink-0" aria-hidden="true" />),
  pencil:
    '<svg viewBox="0 0 24 24" class="mt-1 size-3 shrink-0" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 20h9" /><path d="M16.4 3.6a2 2 0 0 1 2.8 2.8L7.5 18.1 3.5 19l.9-4L16.4 3.6z" /></svg>',
};

// ----- What is open on the page: the bar at a bubble, the catalog, the way back -----

/** Some words of a message: which letters (counted without spaces), and the words themselves. */
type Span = Pick<WordMark, 'start' | 'length' | 'words'>;
interface Ui {
  /** The two rows at a bubble: which message, and where its bubble stands in the window. With `words`: the
   *  emojis alone, at an emoji that stands on those words. */
  bar: { id: string; top: number; bottom: number; left: number; right: number; end: boolean; emojisOnly?: boolean; words?: Span } | null;
  /** The catalog of all emojis, for a message; with `moreWords`, for those words of it. */
  more: string | null;
  moreWords: Span | null;
  /** After a tap on a quote: the message he came from. */
  returnTo: string | null;
  /** The words to light up once the quoted message stands on the page. */
  flash: { id: string; text: string | null } | null;
}
function createUi() {
  let state: Ui = { bar: null, more: null, moreWords: null, returnTo: null, flash: null };
  const listeners = new Set<() => void>();
  return {
    get: () => state,
    set(next: Partial<Ui>) {
      state = { ...state, ...next };
      for (const listener of [...listeners]) listener();
    },
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
}
const ui = createUi();
let goTo: (id: string) => void = () => {};
/** The bar a press has just closed: the tap that follows on the same bubble does not open it again. */
let closed: { id: string; at: number } | null = null;

// ----- Where things stand on a row -----

interface Parts {
  row: HTMLElement;
  column: HTMLElement;
  bubble: HTMLElement;
  /** His own message: the bubble stands at the right, its inner corner is the left one. */
  end: boolean;
}
function partsOf(root: ParentNode, id: string): Parts | null {
  const row = root.querySelector<HTMLElement>(`[data-message-id="${CSS.escape(id)}"]`);
  const column = row?.firstElementChild as HTMLElement | null | undefined;
  if (!row || !column) return null;
  const own = Array.from(column.children).find((each) => each.className.includes('rounded-tr-md')) as HTMLElement | undefined;
  const bubble = own ?? column.querySelector<HTMLElement>(':scope > [data-message-bubble]');
  return bubble ? { row, column, bubble, end: Boolean(own) } : null;
}
const bubbleOf = (target: EventTarget | null): { id: string; parts: Parts } | null => {
  const row = target instanceof Element ? target.closest<HTMLElement>('[data-message-id]') : null;
  const id = row?.dataset.messageId;
  const parts = id && row?.parentElement ? partsOf(row.parentElement, id) : null;
  return id && parts && target instanceof Node && parts.bubble.contains(target) ? { id, parts } : null;
};
const barAt = (id: string, parts: Parts, emojisOnly = false) => {
  const box = parts.bubble.getBoundingClientRect();
  ui.set({ bar: { id, top: box.top, bottom: box.bottom, left: box.left, right: box.right, end: parts.end, emojisOnly } });
};

// ----- The pill on the bubble's inner top corner: reactions, and the eyes -----

// ----- One set of drawings: Google's animated Noto Emoji (CC BY 4.0), played by lottie-web's light build -----
// An emoji that has a file is drawn from it: it plays once when it is put on a message and then stands still
// as the same drawing; the row at hand shows the same drawings, still. One without a file stays the system's
// glyph. The files and the player are in the package (never fetched from outside) and load at first use.

interface Player {
  loadAnimation(options: Record<string, unknown>): {
    totalFrames: number;
    isLoaded: boolean;
    frameRate: number;
    play(): void;
    playSegments(segment: [number, number], force: boolean): void;
    goToAndStop(value: number, isFrame: boolean): void;
    addEventListener(name: string, then: () => void): void;
    destroy(): void;
  };
}
/** The frame a drawing stands on when it stands still. The set's files are loops that begin and end on the
 *  emoji itself, so it is the first frame; the party popper begins and ends folded, and stands on its burst:
 *  it plays up to there and stops. */
const STANDS: Record<string, number> = { '🎉': 28 };
const FILES: Record<string, () => Promise<{ default: unknown }>> = {
  '👀': () => import('../assets/noto/1f440.json'),
  '👍': () => import('../assets/noto/1f44d.json'),
  '❤️': () => import('../assets/noto/2764_fe0f.json'),
  '😂': () => import('../assets/noto/1f602.json'),
  '🎉': () => import('../assets/noto/1f389.json'),
  '✅': () => import('../assets/noto/2705.json'),
};
let player: Promise<Player> | null = null;
const loadPlayer = () =>
  (player ??= new Promise<Player>((resolve, reject) => {
    const have = () => (window as unknown as { lottie?: Player }).lottie;
    if (have()) return resolve(have()!);
    const script = document.createElement('script');
    script.src = playerUrl;
    script.onload = () => (have() ? resolve(have()!) : reject(new Error('no player')));
    script.onerror = () => reject(new Error('no player'));
    document.head.appendChild(script);
  }));
const data = new Map<string, Promise<unknown>>();
const fileOf = (emoji: string) => {
  if (!data.has(emoji)) data.set(emoji, FILES[emoji]().then((file) => file.default));
  return data.get(emoji)!;
};
const copy = (file: unknown) => JSON.parse(JSON.stringify(file));
/** Each drawing standing still (its last frame), as markup: fifty reactions cost fifty small pictures, no player. */
const stills = new Map<string, string>();
const preparing = new Map<string, Promise<void>>();
function prepare(emoji: string): Promise<void> {
  if (!FILES[emoji]) return Promise.resolve();
  if (!preparing.has(emoji)) {
    preparing.set(
      emoji,
      Promise.all([loadPlayer(), fileOf(emoji)]).then(
        ([lottie, file]) =>
          new Promise<void>((resolve) => {
            const box = document.createElement('div');
            box.style.cssText = 'position:absolute;left:-999px;top:0;width:18px;height:18px';
            document.body.appendChild(box);
            const run = lottie.loadAnimation({ container: box, renderer: 'svg', loop: false, autoplay: false, animationData: copy(file) });
            const keep = () => {
              run.goToAndStop(STANDS[emoji] ?? 0, true);
              stills.set(emoji, box.innerHTML);
              run.destroy();
              box.remove();
              resolve();
            };
            if (run.isLoaded) keep();
            else run.addEventListener('DOMLoaded', keep);
          }),
        () => undefined,
      ),
    );
  }
  return preparing.get(emoji)!;
}
const calmly = () => typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
/** While a drawing in it plays, the pill is larger: at 18 px a drawing's own motion is too small to be seen.
 *  It grows away from the bubble's words, by a third: more would reach the time of the message above. It
 *  settles as the play ends. */
function grow(pill: Element | null | undefined, ms: number) {
  if (!pill || calmly()) return;
  pill.animate([{ scale: '1' }, { scale: '1.35', offset: 0.1 }, { scale: '1.35', offset: 0.8 }, { scale: '1' }], { duration: ms, easing: 'ease-in-out' });
}
/** Puts the drawing into `el` (which shows the system's glyph until then). `once`: it plays, then stands. */
function dress(el: HTMLElement, emoji: string, once: boolean) {
  if (!FILES[emoji]) return;
  const still = () => {
    if (el.dataset.playing === undefined && stills.has(emoji)) el.innerHTML = stills.get(emoji)!;
  };
  if (!once || calmly()) {
    if (stills.has(emoji)) still();
    else void prepare(emoji).then(still);
    return;
  }
  el.dataset.playing = '';
  void Promise.all([loadPlayer(), fileOf(emoji), prepare(emoji)]).then(
    ([lottie, file]) => {
      if (!el.isConnected) return;
      el.innerHTML = '';
      // The eyes may be given more time: they look about that many times.
      const times = emoji === EYES ? EYES_TIMES : 1;
      const run = lottie.loadAnimation({ container: el, renderer: 'svg', loop: times > 1 ? times - 1 : false, autoplay: false, animationData: copy(file) });
      run.addEventListener('complete', () => {
        run.destroy();
        delete el.dataset.playing;
        still();
      });
      // Once through, ending on the frame it stands on.
      const start = () => {
        const ms = (((STANDS[emoji] ?? run.totalFrames) / (run.frameRate || 60)) * 1000) * times;
        grow(el.closest('[data-point-pill], [data-words-chip], [data-words-emoji], [data-words-corner]'), Math.max(900, ms));
        if (STANDS[emoji]) run.playSegments([0, STANDS[emoji]], true);
        else run.play();
      };
      if (run.isLoaded) start();
      else run.addEventListener('DOMLoaded', start);
    },
    () => {
      delete el.dataset.playing;
    },
  );
}
/** A place for an emoji: the system's glyph, until its drawing stands there. `flip`: mirrored. */
const glyph = (emoji: string, size = 18, flip = false) =>
  `<span data-glyph="${emoji}" class="grid shrink-0 place-items-center leading-none" style="width:${size}px;height:${size}px;font-size:${Math.round(size * 0.78)}px${flip ? ';transform:scaleX(-1)' : ''}">${emoji}</span>`;

// ----- The eyes -----
// From the set: its own pair, played once when his message is seen (two seconds: they look to one side, blink,
// to the other, blink, and back), then still. Mirrored, so that they begin and end looking at his words (the
// set's pair looks down to the left; his bubble lies down to the right of the corner they stand on).
// Drawn (the second choice): two small eyes that open, roll for a moment, and rest on his words.
const EYES = '👀';
const at = (x: number, y: number) => `translate(${x}px, ${y}px)`;
const REST = at(1, 1.5);
/** How long the eyes move, in seconds: one number (`?roll=4`). Not given: the drawn pupils roll for 2.6 s
 *  (twice round); the set's pair plays its two seconds once, and once more for every two seconds asked for. */
const ROLL = Number(new URLSearchParams(window.location.search).get('roll')) || 0;
const ROLL_MS = (ROLL || 2.6) * 1000;
const EYES_TIMES = ROLL ? Math.max(1, Math.round(ROLL / 2)) : 1;
const drawnEyes = () =>
  `<span class="flex items-center gap-px">${[0, 1]
    .map(
      () =>
        `<span data-eye="" class="relative block shrink-0 border border-muted bg-surface" style="width:8px;height:11px;border-radius:50%"><span data-pupil="" class="absolute block rounded-full bg-foreground" style="width:4px;height:4px;left:1px;top:2.5px;transform:${REST}"></span></span>`,
    )
    .join('')}</span>`;
const eyesHtml = (mode: LabState['eyes']) => (mode === 'drawn' ? drawnEyes() : glyph(EYES, 18, true));
/** The drawn pair arrives: it opens, the pupils roll (round and round, for ROLL_MS), one blink, and they rest. */
function rollEyes(el: HTMLElement, pill: HTMLElement) {
  if (calmly()) return;
  grow(pill, ROLL_MS + 420);
  const eyes = Array.from(el.querySelectorAll<HTMLElement>('[data-eye]'));
  const pupils = Array.from(el.querySelectorAll<HTMLElement>('[data-pupil]'));
  for (const eye of eyes) eye.animate([{ transform: 'scaleY(0)' }, { transform: 'scaleY(1)' }], { duration: 140, easing: 'ease-out' });
  // Once round: up from his words, along the top, down the other side, back along the bottom.
  const round = [at(1, 1.5), at(1.2, 0), at(0.8, -1.6), at(0, -2), at(-0.8, -1.6), at(-1.2, 0), at(-0.8, 1.6), at(0, 2), at(1, 1.5)];
  const turns = Math.max(1, Math.round(ROLL_MS / 1300));
  const frames = Array.from({ length: turns }, () => round).flat().map((transform) => ({ transform }));
  for (const pupil of pupils) pupil.animate(frames, { duration: ROLL_MS, delay: 160, easing: 'ease-in-out' });
  window.setTimeout(() => {
    if (!el.isConnected) return;
    for (const eye of eyes) eye.animate([{ transform: 'scaleY(1)' }, { transform: 'scaleY(0.1)', offset: 0.45 }, { transform: 'scaleY(1)' }], { duration: 160, easing: 'ease-in-out' });
  }, ROLL_MS + 260);
}

interface Item {
  key: string;
  html: string;
  emoji?: string;
  mine?: boolean;
}
function itemsOf(reactions: Reaction[], eyes: boolean, mode: LabState['eyes']): Item[] {
  const items: Item[] = [];
  for (const each of reactions) {
    const had = items.find((item) => item.emoji === each.emoji);
    if (had) {
      had.mine = had.mine || each.by === 'he';
      had.key = `${had.key}+`;
    } else items.push({ key: `r:${each.emoji}`, emoji: each.emoji, mine: each.by === 'he', html: '' });
  }
  for (const item of items) {
    const count = reactions.filter((each) => each.emoji === item.emoji).length;
    item.key = `r:${item.emoji}:${count}:${item.mine ? 'mine' : ''}`;
    item.html = `${glyph(item.emoji!)}${count > 1 ? `<span class="pr-0.5 text-[10px] tabular-nums leading-none text-muted">${count}</span>` : ''}`;
  }
  if (eyes) items.push({ key: `eyes:${mode}`, html: eyesHtml(mode) });
  return items;
}

interface PillMemory {
  keys: string[];
  eyes: boolean;
}
const PILL = 'absolute z-10 flex h-6 items-center gap-px rounded-full border border-edge bg-surface px-1 shadow-elevation-0';

function drawPill(id: string, parts: Parts, items: Item[], memory: Map<string, PillMemory>, first: boolean) {
  const { bubble } = parts;
  let pill = bubble.querySelector<HTMLElement>(':scope > [data-point-pill]');
  const had = memory.get(id) ?? { keys: [], eyes: false };
  if (items.length === 0) {
    memory.delete(id);
    if (pill) {
      const gone = pill;
      after(play(gone, [{ transform: 'none', opacity: 1 }, { transform: 'scale(0.5)', opacity: 0 }], 140, { fill: 'forwards' }), () => gone.remove());
      delete gone.dataset.pointPill;
    }
    return;
  }
  const keys = items.map((each) => each.key);
  if (pill && keys.join('|') === had.keys.join('|')) return;
  const isNew = !pill;
  // What stood there already (a row that comes back onto the page) is put back without a move.
  const quiet = first || (isNew && keys.join('|') === had.keys.join('|'));
  if (!pill) {
    pill = document.createElement('span');
    pill.dataset.pointPill = '';
    pill.className = PILL;
    // Half above the bubble's top edge, half below, on its inner corner; it grows away from the bubble.
    pill.style.top = '-12px';
    pill.style.transformOrigin = parts.end ? 'right center' : 'left center';
    pill.style[parts.end ? 'right' : 'left'] = 'calc(100% - 14px)';
    bubble.style.position = 'relative';
    bubble.appendChild(pill);
  }
  pill.replaceChildren(
    ...items.map((item) => {
      const el = document.createElement(item.emoji ? 'button' : 'span');
      // On the plain pill, his own too: no ground of its own (the owner, 2026-12-26).
      el.className = 'flex h-5 items-center gap-0.5 rounded-full';
      el.innerHTML = item.html;
      // New on this message, or one more of it: it plays once. Put back, there from the start, or one of
      // several taken away: it stands still.
      const before = item.emoji ? had.keys.find((key) => key.startsWith(`r:${item.emoji}:`)) : undefined;
      const fresh = !quiet && !had.keys.includes(item.key) && (!before || Number(before.split(':')[2]) < Number(item.key.split(':')[2]));
      const drawing = el.querySelector<HTMLElement>('[data-glyph]');
      if (drawing) dress(drawing, drawing.dataset.glyph!, fresh);
      if (item.emoji) {
        (el as HTMLButtonElement).type = 'button';
        el.dataset.emoji = item.emoji;
        el.setAttribute('aria-pressed', String(Boolean(item.mine)));
        el.addEventListener('click', (event) => {
          event.stopPropagation();
          lab.react(id, item.emoji!, 'he');
        });
      } else {
        el.dataset.pointEyes = '';
        el.setAttribute('role', 'img');
        el.setAttribute('aria-label', WORD.seen);
        // The drawn pair arrives: it rolls. (The set's own pair plays as every drawing does.)
        if (fresh && !drawing) rollEyes(el, pill!);
      }
      if (fresh) {
        // The eyes turned into the partner's emoji where they stood: a turn. Anything else new: a pop.
        const turned = had.eyes && !items.some((each) => !each.emoji) && item.emoji !== undefined && !had.keys.some((key) => key.startsWith(`r:${item.emoji}:`));
        if (turned) play(el, [{ transform: 'scaleX(0.1)' }, { transform: 'scaleX(1.15)', offset: 0.6 }, { transform: 'none' }], 260);
        else if (!isNew) play(el, [{ transform: 'scale(0.3)', opacity: 0 }, { transform: 'scale(1.15)', opacity: 1, offset: 0.55 }, { transform: 'none', opacity: 1 }], 300);
      }
      return el;
    }),
  );
  if (isNew && !quiet) {
    play(pill, [{ transform: 'scale(0.3) rotate(-14deg)', opacity: 0 }, { transform: 'scale(1.15) rotate(6deg)', opacity: 1, offset: 0.55 }, { transform: 'none', opacity: 1 }], 340);
  }
  // Never past the page's own margin: a pill at a full-width bubble moves in over its corner.
  pill.style.transform = '';
  const box = pill.getBoundingClientRect();
  const room = parts.row.getBoundingClientRect();
  const over = parts.end ? room.left + 16 - box.left : box.right - (room.right - 16);
  if (over > 0) pill.style.transform = `translateX(${parts.end ? over : -over}px)`;
  memory.set(id, { keys, eyes: items.some((each) => !each.emoji) });
}

// ----- A quote at the top of a bubble -----

function drawQuote(id: string, parts: Parts, quote: Quote | null) {
  const { bubble } = parts;
  let el = bubble.querySelector<HTMLButtonElement>(':scope > [data-point-quote]');
  if (!quote) {
    el?.remove();
    return;
  }
  const key = JSON.stringify(quote);
  if (el?.dataset.pointQuote === key) {
    if (el !== bubble.firstElementChild) bubble.insertBefore(el, bubble.firstChild);
    return;
  }
  if (!el) {
    el = document.createElement('button');
    el.type = 'button';
    el.addEventListener('click', (event) => {
      event.stopPropagation();
      const now = lab.get().messages.find((each) => each.id === id) as (WorkbenchMessage & { quote?: Quote }) | undefined;
      if (!now?.quote || now.quote.state !== 'ok') return;
      ui.set({ bar: null, returnTo: id, flash: { id: now.quote.message_id, text: now.quote.sentence ? now.quote.text : null } });
      goTo(now.quote.message_id);
    });
  }
  el.dataset.pointQuote = key;
  // Quiet words over a hairline: the bubble stays one surface.
  el.className = 'mb-2 flex w-full items-start gap-1.5 border-b border-edge pb-2 text-left text-xs leading-5 text-muted disabled:cursor-default';
  el.disabled = quote.state !== 'ok';
  const words =
    quote.state !== 'ok'
      ? WORD.withdrawn
      : quote.kind === 'image'
        ? WORD.picture
        : quote.kind === 'file'
          ? (quote.name ?? WORD.file)
          : quote.text;
  el.innerHTML = `${ICON.quoteSmall}<span class="line-clamp-2 min-w-0 break-words">${escape(words)}</span>${quote.changed ? ICON.pencil : ''}`;
  if (quote.state === 'ok' && quote.kind === 'image') {
    const target = lab.get().messages.find((each) => each.id === quote.message_id);
    const url = (target?.content as { attachments?: { url?: string }[] } | null)?.attachments?.[0]?.url;
    if (url) {
      const picture = document.createElement('img');
      picture.className = 'size-9 shrink-0 rounded object-cover';
      picture.alt = '';
      picture.src = url;
      el.insertBefore(picture, el.children[1] ?? null);
    }
  }
  bubble.insertBefore(el, bubble.firstChild);
}
const escape = (text: string) => text.replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' })[c] ?? c);

// ----- The quote he is about to send: above the box, as a picture he attached stands there -----

function drawDraft(state: LabState) {
  const composer = document.querySelector<HTMLElement>('[data-composer-root]');
  if (!composer) return;
  let el = composer.querySelector<HTMLElement>(':scope > [data-point-draft]');
  const quote = state.draft ? lab.quoteOf(state.draft.id, state.draft.text) : null;
  if (!quote) {
    el?.remove();
    return;
  }
  const key = JSON.stringify(quote);
  if (el?.dataset.pointDraft === key) return;
  if (!el) {
    el = document.createElement('div');
    composer.insertBefore(el, composer.firstChild);
  }
  el.dataset.pointDraft = key;
  el.className = 'flex items-center gap-1.5 rounded-lg border border-edge bg-surface py-1 pl-2.5 pr-1 text-xs leading-5 text-muted';
  const words = quote.kind === 'image' ? WORD.picture : quote.kind === 'file' ? (quote.name ?? WORD.file) : quote.text;
  el.innerHTML = `${ICON.quoteDraft}<span class="min-w-0 flex-1 truncate">${escape(words)}</span><button type="button" class="grid size-7 shrink-0 place-items-center rounded-full text-muted" aria-label="${WORD.drop}">${ICON.close}</button>`;
  el.querySelector('button')?.addEventListener('click', () => lab.setDraft(null));
}

// ----- The shipped selection bar: a row of emojis above its actions, and its 引用 puts the quote in the box -----

const ITEM = 'inline-flex h-9 shrink-0 items-center gap-1.5 whitespace-nowrap px-3 text-[13px] font-medium text-foreground';
/** What he has selected: in which message, which words of it. */
interface Picked {
  id: string;
  span: Span;
  text: string;
  at: number;
}
function selectionPick(): Picked | null {
  const selection = window.getSelection();
  if (!selection || selection.isCollapsed || selection.rangeCount === 0 || !selection.anchorNode) return null;
  const inside = (node: Node | null) => bubbleOf(node instanceof Element ? node : (node?.parentElement ?? null));
  const from = inside(selection.anchorNode);
  const to = inside(selection.focusNode);
  if (!from || !to || from.id !== to.id) return null;
  const span = spanOf(from.parts.bubble, selection.getRangeAt(0));
  const text = selection.toString().replace(/\s+/g, ' ').trim();
  return span && text ? { id: from.id, span, text, at: performance.now() } : null;
}
/** The last selection that stood. On a phone a touch on the bar can take the selection away before the bar's
 *  button hears of it: the button then acts on what was selected a moment ago. */
let picked: Picked | null = null;
const pickedNow = () => selectionPick() ?? (picked && performance.now() - picked.at < 4000 ? picked : null);
/** A button of the bar acts when the finger lifts, as the shipped ones do: the bar may be gone before a click
 *  would arrive. A click alone (a screen reader, a key) acts too. */
function press(el: HTMLElement, run: () => void) {
  let acted = -1000;
  el.addEventListener('pointerdown', (event) => event.preventDefault());
  el.addEventListener('pointerup', (event) => {
    event.preventDefault();
    acted = event.timeStamp;
    run();
  });
  el.addEventListener('touchend', (event) => event.preventDefault());
  el.addEventListener('click', (event) => {
    if (event.timeStamp - acted > 700) run();
  });
}
function dressToolbar(bar: HTMLElement) {
  if (bar.dataset.pointDressed !== undefined) return;
  const target = pickedNow();
  if (!target) return;
  bar.dataset.pointDressed = '';
  bar.style.flexWrap = 'wrap';
  bar.style.width = 'max-content';
  const done = () => window.getSelection()?.removeAllRanges();
  // The emojis: a row of their own, over a hairline. One of them goes on the selected words.
  const row = document.createElement('div');
  row.dataset.pointEmojis = '';
  row.className = 'flex w-full basis-full items-center justify-between border-b border-border px-1';
  for (const emoji of QUICK) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'grid size-10 place-items-center rounded-full text-xl leading-none';
    button.setAttribute('aria-label', emoji);
    button.innerHTML = glyph(emoji, 26);
    dress(button.firstElementChild as HTMLElement, emoji, false);
    press(button, () => {
      const now = pickedNow() ?? target;
      lab.markWords(now.id, { ...now.span, emoji });
      done();
    });
    row.appendChild(button);
  }
  const more = document.createElement('button');
  more.type = 'button';
  more.className = 'grid size-10 place-items-center rounded-full text-muted';
  more.setAttribute('aria-label', WORD.more);
  more.innerHTML = ICON.react;
  press(more, () => {
    const now = pickedNow() ?? target;
    ui.set({ more: now.id, moreWords: now.span });
    done();
  });
  row.appendChild(more);
  bar.insertBefore(row, bar.firstChild);
  // Its own 引用 pastes the words into the box; here the quote goes above the box and travels with the message.
  const shipped = Array.from(bar.querySelectorAll('button')).find((each) => each.textContent?.trim() === WORD.quote);
  const quote = document.createElement('button');
  quote.type = 'button';
  quote.className = ITEM;
  quote.innerHTML = `<span class="text-muted">${ICON.quote}</span>${WORD.quote}`;
  press(quote, () => {
    const now = pickedNow() ?? target;
    lab.setDraft({ id: now.id, text: now.text });
    done();
  });
  if (shipped) {
    shipped.style.display = 'none';
    bar.insertBefore(quote, shipped);
  } else {
    const rule = document.createElement('span');
    rule.className = 'h-5 w-px bg-border';
    row.after(quote, rule);
  }
  // The bar measures itself again, now that it is taller.
  document.dispatchEvent(new Event('selectionchange'));
}

// ----- With a mouse: two small buttons beside the bubble under the pointer -----

function hoverButtons(root: HTMLElement) {
  const el = document.createElement('div');
  el.dataset.pointHover = '';
  el.className = 'absolute z-10 hidden items-center gap-0.5';
  let at: { id: string; parts: Parts } | null = null;
  const button = (label: string, html: string, act: (id: string, parts: Parts) => void) => {
    const made = document.createElement('button');
    made.type = 'button';
    made.className = 'grid size-7 place-items-center rounded-full text-muted hover:bg-surface hover:text-foreground';
    made.setAttribute('aria-label', label);
    made.innerHTML = html;
    made.addEventListener('click', (event) => {
      event.stopPropagation();
      if (at) act(at.id, at.parts);
    });
    el.appendChild(made);
  };
  button(WORD.more, ICON.react, (id, parts) => barAt(id, parts, true));
  button(WORD.quote, ICON.quote, (id) => lab.setDraft({ id, text: null }));
  const fine = window.matchMedia('(hover: hover) and (pointer: fine)');
  const over = (event: MouseEvent) => {
    if (!fine.matches) return;
    const row = event.target instanceof Element ? event.target.closest<HTMLElement>('[data-message-id]') : null;
    const id = row?.dataset.messageId;
    const parts = id && row?.parentElement ? partsOf(row.parentElement, id) : null;
    if (!id || !parts) return;
    if (at?.id === id && el.isConnected) return;
    at = { id, parts };
    parts.column.style.position = 'relative';
    parts.column.appendChild(el);
    el.style.display = 'flex';
    el.style.top = `${parts.bubble.offsetTop + 14}px`;
    el.style.left = parts.end ? '' : `${parts.bubble.offsetLeft + parts.bubble.offsetWidth + 6}px`;
    el.style.right = parts.end ? `${parts.column.offsetWidth - parts.bubble.offsetLeft + 6}px` : '';
  };
  const out = (event: MouseEvent) => {
    if (event.relatedTarget instanceof Node && root.contains(event.relatedTarget)) return;
    el.style.display = 'none';
    at = null;
  };
  root.addEventListener('mouseover', over);
  root.addEventListener('mouseleave', out);
  return () => {
    root.removeEventListener('mouseover', over);
    root.removeEventListener('mouseleave', out);
    el.remove();
  };
}

// ----- The words of a message, letter by letter -----

/** What is not the message's own words: everything this layer puts on, and what the page keeps out of sight. */
const NOT_WORDS = '[data-point-quote], [data-point-pill], [data-words-mark], [data-words-lines], [data-words-chip], [data-words-light], [data-since-line], [data-changed-diff], button, .sr-only';
interface Letter {
  node: Text;
  at: number;
}
/** Every letter of the message that is not a space, with the place it stands at. */
function lettersOf(bubble: HTMLElement): Letter[] {
  const walker = document.createTreeWalker(bubble, NodeFilter.SHOW_TEXT, {
    acceptNode: (node) => (node.parentElement?.closest(NOT_WORDS) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
  });
  const letters: Letter[] = [];
  for (let node = walker.nextNode() as Text | null; node; node = walker.nextNode() as Text | null) {
    for (let index = 0; index < node.data.length; index += 1) if (!/\s/.test(node.data[index])) letters.push({ node, at: index });
  }
  return letters;
}
const wordsOf = (letters: Letter[]) => letters.map((each) => each.node.data[each.at]).join('');
/** Which letters a selection covers. */
function spanOf(bubble: HTMLElement, range: Range): Span | null {
  const letters = lettersOf(bubble);
  let start = -1;
  let end = -1;
  letters.forEach((each, index) => {
    if (!range.intersectsNode(each.node)) return;
    if (range.comparePoint(each.node, each.at) !== 0 || range.comparePoint(each.node, each.at + 1) !== 0) return;
    if (start < 0) start = index;
    end = index;
  });
  return start < 0 ? null : { start, length: end - start + 1, words: wordsOf(letters.slice(start, end + 1)) };
}
interface Line {
  left: number;
  right: number;
  top: number;
  bottom: number;
}
/** Where those letters stand, line by line, inside the bubble: one stretch per line, through bold and code. */
function linesOf(bubble: HTMLElement, letters: Letter[], span: { start: number; length: number }): Line[] {
  const home = bubble.getBoundingClientRect();
  const dx = home.left + bubble.clientLeft;
  const dy = home.top + bubble.clientTop;
  const lines: Line[] = [];
  const piece = document.createRange();
  const last = Math.min(letters.length, span.start + span.length) - 1;
  for (let index = Math.max(0, span.start); index <= last; ) {
    // One piece of text at a time: a range over whole elements would answer with their blocks.
    const node = letters[index].node;
    let to = index;
    while (to + 1 <= last && letters[to + 1].node === node) to += 1;
    piece.setStart(node, letters[index].at);
    piece.setEnd(node, letters[to].at + 1);
    for (const box of Array.from(piece.getClientRects())) {
      if (box.width < 0.5) continue;
      const now = { left: box.left - dx, right: box.right - dx, top: box.top - dy, bottom: box.bottom - dy };
      const line = lines.find((each) => Math.min(each.bottom, now.bottom) - Math.max(each.top, now.top) > Math.min(each.bottom - each.top, now.bottom - now.top) / 2);
      if (!line) lines.push(now);
      else {
        line.left = Math.min(line.left, now.left);
        line.right = Math.max(line.right, now.right);
        line.top = Math.min(line.top, now.top);
        line.bottom = Math.max(line.bottom, now.bottom);
      }
    }
    index = to + 1;
  }
  return lines.sort((a, b) => a.top - b.top || a.left - b.left);
}

// ----- The words light up once -----

function lightWords(bubble: HTMLElement, lines: Line[]) {
  bubble.style.position = 'relative';
  for (const line of lines) {
    const light = document.createElement('span');
    light.dataset.wordsLight = '';
    light.className = 'pointer-events-none absolute rounded-sm bg-mint/40';
    light.style.left = `${line.left - 1}px`;
    light.style.top = `${line.top - 1}px`;
    light.style.width = `${line.right - line.left + 2}px`;
    light.style.height = `${line.bottom - line.top + 2}px`;
    bubble.appendChild(light);
    // Once: in, a moment, out.
    const run = light.animate([{ opacity: 0 }, { opacity: 1, offset: 0.12 }, { opacity: 1, offset: 0.75 }, { opacity: 0 }], { duration: 1800, easing: 'ease-out', fill: 'forwards' });
    void run.finished.then(() => light.remove(), () => light.remove());
  }
}
function lightUp(parts: Parts, text: string) {
  const letters = lettersOf(parts.bubble);
  const want = text.replace(/\s+/g, '');
  const from = wordsOf(letters).indexOf(want);
  if (from < 0 || want.length === 0) return;
  lightWords(parts.bubble, linesOf(parts.bubble, letters, { start: from, length: want.length }));
}

// ----- His emoji on some words -----
// The words get a pale mint line under them, in both forms. The emoji stands
//   corner   smaller than the letters, on the upper right corner of the words' last line, out of the flow:
//            nothing moves. Words and emoji are one thing to the finger and to the pointer;
//   inline   small, in the line, right after the words: the rest of that line makes room for it;
//   edge     on a small chip on the bubble's inner edge, beside the line the words end on: nothing moves.
// A tap on it lights its words and brings the emojis: the same one takes it back, another takes its place.

/** The emoji on the corner: its size, how far its middle stands right of and above the upper right corner of the
 *  words' last line, and the width of the ring of ground around it (`?corner=12,3,-1,1.5`, for comparing). */
const CORNER = (() => {
  const given = new URLSearchParams(window.location.search).get('corner')?.split(',').map(Number) ?? [];
  const pick = (index: number, usual: number) => (Number.isFinite(given[index]) ? given[index] : usual);
  return { size: pick(0, 12), dx: pick(1, 3), dy: pick(2, -1), ring: pick(3, 1.5) };
})();
/** The opaque colour that stands under some words: every ground from the page down to their block, one over the
 *  other. The emoji's ring is of this colour, so that it stands clear of the letters it touches. */
function groundOf(node: Node, bubble: HTMLElement): string {
  let el = node.parentElement;
  while (el && el !== bubble && getComputedStyle(el).display.startsWith('inline')) el = el.parentElement;
  const context = document.createElement('canvas').getContext('2d', { willReadFrequently: true });
  if (!el || !context) return 'transparent';
  const grounds: string[] = [];
  for (let at: HTMLElement | null = el; at; at = at.parentElement) grounds.push(getComputedStyle(at).backgroundColor);
  context.canvas.width = context.canvas.height = 1;
  context.fillStyle = 'white';
  context.fillRect(0, 0, 1, 1);
  for (const ground of grounds.reverse()) {
    // A colour the canvas does not read leaves nothing, not the one before it again.
    context.fillStyle = 'transparent';
    context.fillStyle = ground;
    context.fillRect(0, 0, 1, 1);
  }
  const [red, green, blue] = context.getImageData(0, 0, 1, 1).data;
  return `rgb(${red} ${green} ${blue})`;
}
/** Where his passages stand in a bubble, for a finger or a pointer: the words line by line, and the emoji. */
interface Spot {
  key: string;
  lines: Line[];
  emoji: Line | null;
}
const spots = new WeakMap<HTMLElement, Spot[]>();
/** The passage at a point of the window: on its words, the whole height of their lines, or on its emoji with a
 *  little room around it. */
function spotAt(bubble: HTMLElement, x: number, y: number): Spot | null {
  const all = spots.get(bubble);
  if (!all) return null;
  const home = bubble.getBoundingClientRect();
  const px = x - home.left - bubble.clientLeft;
  const py = y - home.top - bubble.clientTop;
  return (
    all.find((each) => each.lines.some((line) => px >= line.left - 1 && px <= line.right + 1 && py >= line.top - 3 && py <= line.bottom + 3)) ??
    all.find((each) => each.emoji && px >= each.emoji.left - 5 && px <= each.emoji.right + 5 && py >= each.emoji.top - 5 && py <= each.emoji.bottom + 5) ??
    null
  );
}

const keyOf = (mark: { start: number; length: number }) => `${mark.start}:${mark.length}`;
const sigOf = (mark: WordMark) => `${mark.words.replace(/\s+/g, '')}|${mark.emoji}`;
/** Bold, code and the like: an emoji at their end stands after them, not inside them. */
const INLINE = /^(STRONG|EM|B|I|CODE|A|DEL|S|U|MARK|SPAN|KBD)$/;
/** The text an emoji in the line cut off from the text before it; joined again when the emoji leaves. */
const tails = new WeakMap<HTMLElement, Text>();
/** What moved when an emoji landed, for the one who measures: the bubble's height, and the letters that went
 *  to another line or along their line. */
interface Moved {
  form: string;
  words: string;
  grew: number;
  jumped: number;
  shifted: number;
  by: number;
  of: number;
}
const moved: Moved[] = [];
(window as unknown as { __wordsMoved?: Moved[] }).__wordsMoved = moved;
function placesOf(bubble: HTMLElement, letters: Letter[]) {
  const home = bubble.getBoundingClientRect();
  const one = document.createRange();
  return {
    height: bubble.offsetHeight,
    at: letters.map((each) => {
      one.setStart(each.node, each.at);
      one.setEnd(each.node, each.at + 1);
      const box = one.getBoundingClientRect();
      return { left: box.left - home.left, top: box.top - home.top };
    }),
  };
}
function measure(form: string, mark: WordMark, before: ReturnType<typeof placesOf>, after: ReturnType<typeof placesOf>) {
  let jumped = 0;
  let shifted = 0;
  let by = 0;
  before.at.forEach((was, index) => {
    const now = after.at[index];
    if (!now) return;
    if (Math.abs(now.top - was.top) > 2) jumped += 1;
    else if (Math.abs(now.left - was.left) > 0.5) {
      shifted += 1;
      by = Math.max(by, Math.round(Math.abs(now.left - was.left)));
    }
  });
  moved.push({ form, words: mark.words, grew: after.height - before.height, jumped, shifted, by, of: before.at.length });
}

/** Where the box some words stand in is cut, from the bubble's left edge: nothing of his mark is drawn beyond it. */
function cutOf(bubble: HTMLElement, node: Node, origin: number) {
  let left = -Infinity;
  let right = Infinity;
  for (let el = node.parentElement; el && el !== bubble; el = el.parentElement) {
    if (getComputedStyle(el).overflowX === 'visible') continue;
    const from = el.getBoundingClientRect().left + el.clientLeft - origin;
    left = Math.max(left, from);
    right = Math.min(right, from + el.clientWidth);
  }
  return { left, right };
}

function openWords(id: string, key: string, el: HTMLElement | null, bubble: HTMLElement) {
  const mark = (lab.get().marks[id] ?? []).find((each) => keyOf(each) === key);
  if (!mark) return;
  if (closed && closed.id === `${id}:${key}` && performance.now() - closed.at < 600) return;
  const lines = linesOf(bubble, lettersOf(bubble), mark);
  let box: { top: number; bottom: number; x: number } | null = null;
  if (el && el.dataset.wordsCorner === undefined) {
    const at = el.getBoundingClientRect();
    box = { top: at.top, bottom: at.bottom, x: at.left + at.width / 2 };
  } else if (lines.length) {
    // On the corner the emoji stands above its line: the row goes under the words, at their end.
    const home = bubble.getBoundingClientRect();
    const last = lines[lines.length - 1];
    box = { top: home.top + bubble.clientTop + lines[0].top, bottom: home.top + bubble.clientTop + last.bottom, x: home.left + bubble.clientLeft + last.right };
  }
  if (!box) return;
  ui.set({ bar: { id, top: box.top, bottom: box.bottom, left: box.x, right: box.x, end: false, emojisOnly: true, words: { start: mark.start, length: mark.length, words: mark.words } } });
  lightWords(bubble, lines);
}
const CHIP = "absolute z-10 grid size-5 place-items-center border border-edge bg-surface shadow-elevation-0 after:absolute after:-inset-y-3 after:content-['']";
/** Several on one line are one pill: round at its two ends only, no line between its emojis. */
const CHIP_IN_PILL = {
  start: { first: 'rounded-l-full border-r-0', middle: 'border-x-0', last: 'rounded-r-full border-l-0' },
  end: { first: 'rounded-r-full border-l-0', middle: 'border-x-0', last: 'rounded-l-full border-r-0' },
} as const;
const POP: Keyframe[] = [{ transform: 'scale(0.3)', opacity: 0 }, { transform: 'scale(1.2)', opacity: 1, offset: 0.55 }, { transform: 'none', opacity: 1 }];

/** The emoji in the line, right after the last of its words. */
function putIn(id: string, bubble: HTMLElement, letters: Letter[], mark: WordMark) {
  const key = keyOf(mark);
  const { node, at } = letters[mark.start + mark.length - 1];
  const el = document.createElement('span');
  el.dataset.wordsMark = key;
  el.dataset.emoji = mark.emoji;
  // Not part of the words: a selection passes over it. It never begins a line alone: it keeps to its last word.
  el.style.cssText = 'user-select:none;-webkit-user-select:none;white-space:nowrap';
  el.appendChild(document.createTextNode('\u2060'));
  const button = document.createElement('button');
  button.type = 'button';
  button.dataset.wordsEmoji = '';
  button.setAttribute('aria-label', mark.emoji);
  button.className = "relative inline-grid place-items-center after:absolute after:-inset-x-1 after:-inset-y-1.5 after:content-['']";
  button.style.cssText = 'width:16px;height:16px;margin:0 1px 0 2px;vertical-align:-3px;transform-origin:center 75%';
  button.innerHTML = glyph(mark.emoji, 16);
  button.addEventListener('click', (event) => {
    event.stopPropagation();
    openWords(id, key, button, bubble);
  });
  el.appendChild(button);
  let anchor: Node = node;
  if (at + 1 < node.data.length) tails.set(el, node.splitText(at + 1));
  else {
    while (anchor.parentElement && anchor.parentElement !== bubble && INLINE.test(anchor.parentElement.tagName) && anchor === anchor.parentElement.lastChild) anchor = anchor.parentElement;
  }
  anchor.parentNode?.insertBefore(el, anchor.nextSibling);
  return button;
}
function takeOut(el: HTMLElement) {
  const head = el.previousSibling;
  const tail = tails.get(el);
  el.remove();
  if (tail?.isConnected && head instanceof Text && head.nextSibling === tail) {
    head.appendData(tail.data);
    tail.remove();
  }
}

function drawWords(id: string, parts: Parts, marks: WordMark[], form: LabState['form'], memory: Map<string, Set<string>>, first: boolean) {
  const { bubble } = parts;
  const known = memory.get(id);
  let letters = lettersOf(bubble);
  // A mark made before its words stood on the page is found by its words.
  for (const mark of marks) {
    if (mark.start >= 0) continue;
    const want = mark.words.replace(/\s+/g, '');
    const from = wordsOf(letters).indexOf(want);
    if (from >= 0) lab.foundWords(id, mark, from, want.length);
  }
  const live = marks.filter((each) => each.start >= 0 && each.start + each.length <= letters.length).sort((a, b) => a.start - b.start);
  // What stood there already (the page opens, a row comes back onto it) is put back without a move.
  const fresh = (mark: WordMark) => !first && !(known?.has(sigOf(mark)) ?? false);
  bubble.style.position = 'relative';

  // In the line.
  const inline = new Map(form === 'inline' ? live.map((each) => [keyOf(each), each] as const) : []);
  for (const el of Array.from(bubble.querySelectorAll<HTMLElement>('[data-words-mark]'))) {
    const mark = inline.get(el.dataset.wordsMark ?? '');
    if (!mark) {
      takeOut(el);
      continue;
    }
    inline.delete(keyOf(mark));
    if (el.dataset.emoji === mark.emoji) continue;
    // Another emoji takes its place: nothing moves.
    el.dataset.emoji = mark.emoji;
    const button = el.querySelector<HTMLElement>('[data-words-emoji]');
    if (!button) continue;
    button.setAttribute('aria-label', mark.emoji);
    button.innerHTML = glyph(mark.emoji, 16);
    dress(button.firstElementChild as HTMLElement, mark.emoji, fresh(mark));
  }
  for (const mark of inline.values()) {
    letters = lettersOf(bubble);
    const lands = fresh(mark);
    const before = lands ? placesOf(bubble, letters) : null;
    const button = putIn(id, bubble, letters, mark);
    if (before) measure('inline', mark, before, placesOf(bubble, lettersOf(bubble)));
    dress(button.firstElementChild as HTMLElement, mark.emoji, lands);
    if (lands) play(button, POP, 300);
  }
  letters = lettersOf(bubble);
  const lines = live.map((each) => linesOf(bubble, letters, each));
  // In the line, the line under the words goes on under the emoji: words and emoji read as one mark of his.
  if (form === 'inline') {
    const dx = bubble.getBoundingClientRect().left + bubble.clientLeft;
    live.forEach((each, index) => {
      const last = lines[index][lines[index].length - 1];
      const box = bubble.querySelector<HTMLElement>(`[data-words-mark="${keyOf(each)}"]`)?.getBoundingClientRect();
      if (last && box && box.width > 0) last.right = Math.max(last.right, box.right - dx);
    });
  }

  // On the edge: a chip beside the line the words end on. Those that end on one line join into one pill, outward,
  // in the order of their words.
  const edge = new Map(form === 'edge' ? live.map((each, index) => [keyOf(each), { mark: each, line: lines[index][lines[index].length - 1] }] as const) : []);
  for (const el of Array.from(bubble.querySelectorAll<HTMLElement>(':scope > [data-words-chip]'))) {
    if (!edge.get(el.dataset.wordsChip ?? '')?.line) el.remove();
  }
  const middles = [...edge.values()].filter((each) => each.line).map((each) => Math.round((each.line.top + each.line.bottom) / 2));
  const taken: number[] = [];
  for (const [key, { mark, line }] of edge) {
    if (!line) continue;
    let el = bubble.querySelector<HTMLElement>(`:scope > [data-words-chip="${key}"]`);
    const lands = fresh(mark);
    const isNew = !el;
    if (!el) {
      const before = lands ? placesOf(bubble, letters) : null;
      el = document.createElement('button');
      (el as HTMLButtonElement).type = 'button';
      el.dataset.wordsChip = key;
      el.className = `${CHIP} rounded-full`;
      el.style.transformOrigin = parts.end ? 'right center' : 'left center';
      const self = el;
      el.addEventListener('click', (event) => {
        event.stopPropagation();
        openWords(id, key, self, bubble);
      });
      bubble.appendChild(el);
      if (before) measure('edge', mark, before, placesOf(bubble, letters));
    }
    if (el.dataset.emoji !== mark.emoji) {
      el.dataset.emoji = mark.emoji;
      el.setAttribute('aria-label', mark.emoji);
      el.innerHTML = glyph(mark.emoji, 14);
      dress(el.firstElementChild as HTMLElement, mark.emoji, lands);
      if (lands && isNew) play(el, POP, 300);
    }
    const middle = Math.round((line.top + line.bottom) / 2);
    const beside = taken.filter((each) => Math.abs(each - middle) < 12).length;
    const together = middles.filter((each) => Math.abs(each - middle) < 12).length;
    taken.push(middle);
    const place = together === 1 ? 'single' : beside === 0 ? 'first' : beside === together - 1 ? 'last' : 'middle';
    const reach = place === 'single' || place === 'last' ? (parts.end ? 'after:-left-6 after:-right-1' : 'after:-left-1 after:-right-6') : 'after:inset-x-0';
    el.className = `${CHIP} ${place === 'single' ? 'rounded-full' : CHIP_IN_PILL[parts.end ? 'end' : 'start'][place]} ${reach}`;
    el.style.top = `${middle - 10}px`;
    el.style[parts.end ? 'right' : 'left'] = `calc(100% - 9.5px + ${beside * 19}px)`;
    // Toward its neighbour a part is cut at its own edge; elsewhere its shadow and the room around it for a finger stay.
    const inner = place === 'single' || place === 'first' ? '-8px' : '0';
    const outer = place === 'single' || place === 'last' ? '-24px' : '0';
    el.style.clipPath = place === 'single' ? '' : `inset(-12px ${parts.end ? inner : outer} -12px ${parts.end ? outer : inner})`;
  }

  const home = bubble.getBoundingClientRect();
  const origin = home.left + bubble.clientLeft;

  // On the corner: smaller than the letters, its middle just outside the upper right corner of the words' last
  // line. It stands on the bubble, not in the text: no letter changes its place.
  const corner = new Map(form === 'corner' ? live.map((each, index) => [keyOf(each), { mark: each, line: lines[index][lines[index].length - 1] }] as const) : []);
  for (const el of Array.from(bubble.querySelectorAll<HTMLElement>(':scope > [data-words-corner]'))) {
    if (!corner.get(el.dataset.wordsCorner ?? '')?.line) el.remove();
  }
  const pill = bubble.querySelector<HTMLElement>(':scope > [data-point-pill]')?.getBoundingClientRect();
  const emojis = new Map<string, Line>();
  for (const [key, { mark, line }] of corner) {
    if (!line) continue;
    let el = bubble.querySelector<HTMLElement>(`:scope > [data-words-corner="${key}"]`);
    const lands = fresh(mark);
    const isNew = !el;
    if (!el) {
      const before = lands ? placesOf(bubble, letters) : null;
      el = document.createElement('button');
      (el as HTMLButtonElement).type = 'button';
      el.dataset.wordsCorner = key;
      el.className = 'absolute z-10 grid place-items-center transition-[scale] duration-150 data-[hot]:scale-125 motion-reduce:transition-none';
      el.style.width = el.style.height = `${CORNER.size}px`;
      const self = el;
      el.addEventListener('click', (event) => {
        event.stopPropagation();
        openWords(id, key, self, bubble);
      });
      bubble.appendChild(el);
      if (before) measure('corner', mark, before, placesOf(bubble, letters));
    }
    if (el.dataset.emoji !== mark.emoji) {
      el.dataset.emoji = mark.emoji;
      el.setAttribute('aria-label', `${mark.emoji} ${mark.words}`);
      el.innerHTML = glyph(mark.emoji, CORNER.size);
      dress(el.firstElementChild as HTMLElement, mark.emoji, lands);
      if (lands && isNew) play(el, POP, 300);
    }
    // Its words' end is out of sight (a table pushed sideways): it is not shown at another place.
    const end = letters[mark.start + mark.length - 1].node;
    const cut = cutOf(bubble, end, origin);
    const hidden = line.right > cut.right + 1 || line.right < cut.left;
    el.style.display = hidden ? 'none' : '';
    let left = line.right + CORNER.dx - CORNER.size / 2;
    const top = line.top + CORNER.dy - CORNER.size / 2;
    // The bubble's corner is the whole message's: beside its pill, never under it.
    if (pill) {
      const pillLeft = pill.left - origin;
      const pillBottom = pill.bottom - home.top - bubble.clientTop;
      if (top - CORNER.ring < pillBottom + 1 && left + CORNER.size + CORNER.ring > pillLeft - 1) left = pillLeft - 2 - CORNER.ring - CORNER.size;
    }
    el.style.left = `${left}px`;
    el.style.top = `${top}px`;
    const ground = CORNER.ring ? groundOf(end, bubble) : '';
    el.style.filter = ground
      ? [[1, 0], [-1, 0], [0, 1], [0, -1]].map(([x, y]) => `drop-shadow(${x * CORNER.ring}px ${y * CORNER.ring}px 0 ${ground})`).join(' ')
      : '';
    if (!hidden) emojis.set(key, { left, right: left + CORNER.size, top, bottom: top + CORNER.size });
  }

  // The line under the words. It stops where their box is cut: a table wider than its bubble scrolls in its own box.
  const shown = live.map((each, index) => {
    const cut = cutOf(bubble, letters[each.start + each.length - 1].node, origin);
    // On the corner, two passages that touch are two lines: the later one begins a little later.
    const touches = form === 'corner' && index > 0 && live[index - 1].start + live[index - 1].length === each.start;
    return lines[index]
      .map((line, row) => ({ ...line, left: Math.max(line.left + (touches && row === 0 ? 3 : 0), cut.left), right: Math.min(line.right, cut.right) }))
      .filter((line) => line.right - line.left > 1);
  });
  // What a finger or a pointer finds: on the corner, the words and their emoji are one thing.
  if (form === 'corner' && live.length) spots.set(bubble, live.map((each, index) => ({ key: keyOf(each), lines: shown[index], emoji: emojis.get(keyOf(each)) ?? null })));
  else spots.delete(bubble);
  let holder = bubble.querySelector<HTMLElement>(':scope > [data-words-lines]');
  const drawn = JSON.stringify(shown.map((each) => each.map((line) => [Math.round(line.left), Math.round(line.right), Math.round(line.bottom)])));
  if (live.length === 0) holder?.remove();
  else if (!holder || holder.dataset.wordsLines !== drawn) {
    if (!holder) {
      holder = document.createElement('span');
      holder.className = 'pointer-events-none absolute inset-0';
      bubble.appendChild(holder);
    }
    holder.dataset.wordsLines = drawn;
    holder.replaceChildren(
      ...shown.flatMap((each, index) =>
        each.map((line, row) => {
          const under = document.createElement('span');
          under.dataset.wordsOf = keyOf(live[index]);
          under.className = 'absolute rounded-full bg-mint/60 transition-colors duration-150 data-[hot]:bg-mint';
          under.style.left = `${line.left}px`;
          under.style.top = `${line.bottom - 1}px`;
          under.style.width = `${line.right - line.left}px`;
          under.style.height = '2px';
          under.style.transformOrigin = 'left center';
          // It is drawn from left to right when it lands, line after line.
          if (fresh(live[index])) play(under, [{ transform: 'scaleX(0)' }, { transform: 'none' }], 200, { delay: row * 120 });
          return under;
        }),
      ),
    );
  }
  if (live.length === 0 && marks.length === 0) memory.delete(id);
  else memory.set(id, new Set(marks.map(sigOf)));
}

// ----- After every change of the lab or of the page -----

interface Memory {
  first: boolean;
  pills: Map<string, PillMemory>;
  /** Where the eyes stood, and the answer they have already flown to. */
  eyesAt: string | null;
  flown: string | null;
  /** His emojis on words that have been shown, by message. */
  words: Map<string, Set<string>>;
}

function apply(root: HTMLElement, state: LabState, memory: Memory, partner: { name: string; avatar: BotAvatarSpec | null }) {
  const first = memory.first;
  memory.first = false;
  const rows = state.messages as (WorkbenchMessage & { quote?: Quote | null })[];

  // The eyes: on his last seen message, until the partner speaks below it or puts its own emoji on it.
  let last = -1;
  for (let index = rows.length - 1; index >= 0; index -= 1) {
    if (rows[index].author === 'user' && state.seen[rows[index].id]) {
      last = index;
      break;
    }
  }
  const seenId = last >= 0 ? rows[last].id : null;
  const answer = last >= 0 ? rows.slice(last + 1).find((each) => each.author !== 'user') : undefined;
  const reacted = seenId ? (state.reactions[seenId] ?? []).some((each) => each.by === 'it') : false;
  let eyesAt = seenId && !answer && !reacted ? seenId : null;

  // The partner answered: the eyes fly to the answer's face, once it stands on the page.
  if (answer && memory.eyesAt === seenId && seenId && memory.flown !== answer.id && !first) {
    const to = partsOf(root, answer.id);
    const from = partsOf(root, seenId)?.bubble.querySelector<HTMLElement>('[data-point-eyes]');
    if (!to) eyesAt = seenId; // The answer is not on the page yet: they wait for it.
    else {
      memory.flown = answer.id;
      const face = to.bubble.previousElementSibling?.firstElementChild as HTMLElement | null | undefined;
      if (from && face) fly(from, face, state.eyes);
    }
  }
  if (first && answer) memory.flown = answer.id;
  memory.eyesAt = eyesAt;

  const marked = new Set<string>([...Object.keys(state.reactions), ...(eyesAt ? [eyesAt] : []), ...memory.pills.keys()]);
  for (const id of marked) {
    const items = itemsOf(state.reactions[id] ?? [], id === eyesAt, state.eyes);
    const parts = partsOf(root, id);
    if (parts) drawPill(id, parts, items, memory.pills, first);
    // Known from the start, also where the row is not on the page yet.
    else if (first && items.length > 0) memory.pills.set(id, { keys: items.map((each) => each.key), eyes: items.some((each) => !each.emoji) });
  }

  // Quotes: shown when something stands between the two messages, or when words were picked.
  rows.forEach((each, index) => {
    if (!each.quote) return;
    const parts = partsOf(root, each.id);
    if (!parts) return;
    const between = index === 0 || rows[index - 1].id !== each.quote.message_id;
    drawQuote(each.id, parts, each.quote.sentence || each.quote.chosen || between || each.quote.state !== 'ok' ? each.quote : null);
  });
  drawDraft(state);
  // His emojis on words: after the quotes, which move the words they stand above.
  for (const id of new Set([...Object.keys(state.marks), ...memory.words.keys()])) {
    const marks = state.marks[id] ?? [];
    const parts = partsOf(root, id);
    if (parts) drawWords(id, parts, marks, state.form, memory.words, first);
    else if (first && marks.length > 0) memory.words.set(id, new Set(marks.map(sigOf)));
  }
  // A name on the rows a frame or the strip looks for.
  for (const [id, key] of Object.entries(state.cases)) {
    const row = partsOf(root, id)?.row;
    if (row && row.dataset.pointCase !== key) row.dataset.pointCase = key;
  }
  void partner;
}

/** Where an element stands inside `home`, by the page's own layout: a row still on its way in, or a
 *  transcript that scrolls to show it, does not move the answer. */
function placeIn(el: HTMLElement, home: HTMLElement): { x: number; y: number } | null {
  let x = 0;
  let y = 0;
  let at: HTMLElement | null = el;
  while (at && at !== home) {
    x += at.offsetLeft;
    y += at.offsetTop;
    at = at.offsetParent as HTMLElement | null;
  }
  return at === home ? { x, y } : null;
}

const dxSign = (from: HTMLElement, to: HTMLElement) => (to.getBoundingClientRect().left < from.getBoundingClientRect().left ? -1 : 1);

/** The eyes leave the pill and become the answer's face. They travel inside the transcript, so that they
 *  go with it when it scrolls to show the answer. */
function fly(from: HTMLElement, face: HTMLElement, mode: LabState['eyes']) {
  // The nearest part of the transcript that holds both messages.
  let home = face.closest<HTMLElement>('[data-message-id]')?.parentElement ?? null;
  while (home && !home.contains(from)) home = home.parentElement;
  if (!home) return;
  home.style.position = 'relative';
  const start = placeIn(from, home);
  const end = placeIn(face, home);
  if (!start || !end) return;
  const ghost = document.createElement('span');
  ghost.className = 'pointer-events-none absolute z-20 grid place-items-center rounded-full border border-edge bg-surface shadow-elevation-0';
  ghost.style.width = '24px';
  ghost.style.height = '24px';
  ghost.style.left = `${start.x + from.offsetWidth / 2 - 12}px`;
  ghost.style.top = `${start.y + from.offsetHeight / 2 - 12}px`;
  ghost.innerHTML = eyesHtml(mode);
  const drawing = ghost.querySelector<HTMLElement>('[data-glyph]');
  if (drawing) dress(drawing, EYES, false);
  // On their way the drawn ones look where they go.
  for (const pupil of ghost.querySelectorAll<HTMLElement>('[data-pupil]')) pupil.style.transform = at(dxSign(from, face), 1.5);
  home.appendChild(ghost);
  const dx = end.x + face.offsetWidth / 2 - (start.x + from.offsetWidth / 2);
  const dy = end.y + face.offsetHeight / 2 - (start.y + from.offsetHeight / 2);
  const grow = face.offsetWidth / 24 || 1;
  // The face appears as the eyes arrive; the name waits for what travels across its place.
  play(face, [{ opacity: 0 }, { opacity: 0, offset: 0.8 }, { opacity: 1 }], 400, { easing: 'linear' });
  for (const beside of Array.from(face.parentElement?.children ?? [])) {
    if (beside !== face) play(beside, [{ opacity: 0 }, { opacity: 0, offset: 0.75 }, { opacity: 1 }], 480, { easing: 'linear' });
  }
  // The way takes four fifths of the time, on a curve of its own; the last fifth they give way to the face.
  after(
    play(
      ghost,
      [
        { transform: 'none', opacity: 1, easing: 'cubic-bezier(0.4, 0, 0.2, 1)' },
        { transform: `translate(${dx}px, ${dy}px) scale(${grow})`, opacity: 1, offset: 0.8, easing: 'linear' },
        { transform: `translate(${dx}px, ${dy}px) scale(${grow})`, opacity: 0 },
      ],
      400,
      { easing: 'linear', fill: 'forwards' },
    ),
    () => ghost.remove(),
  );
}

// ----- The parts drawn by React: the two rows at a bubble, the catalog, the way back -----

function BubbleBar() {
  const state = useSyncExternalStore(ui.subscribe, ui.get);
  const all = useSyncExternalStore(lab.subscribe, lab.get);
  const bar = state.bar;
  const el = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const node = el.current;
    if (!bar || !node) return;
    // Above the bubble when there is room, else under it; never past the window's edge.
    const height = node.offsetHeight;
    const width = node.offsetWidth;
    const above = bar.top - height - 8;
    const below = bar.bottom + 8;
    // At an emoji on words it stands under their line when there is room: the words stay in sight.
    const under = bar.words && below + height + 8 <= window.innerHeight;
    node.style.top = `${under ? below : above >= 8 ? above : Math.min(window.innerHeight - height - 8, below)}px`;
    const wish = (bar.end ? bar.left : bar.right) - width / 2;
    node.style.left = `${Math.max(8, Math.min(window.innerWidth - width - 8, wish))}px`;
    play(node, [{ opacity: 0, transform: 'scale(0.96)' }, { opacity: 1, transform: 'none' }], 140);
  }, [bar]);
  useEffect(() => {
    if (!bar) return;
    const close = (event: Event) => {
      if (event.target instanceof Node && el.current?.contains(event.target)) return;
      closed = { id: bar.words ? `${bar.id}:${keyOf(bar.words)}` : bar.id, at: performance.now() };
      ui.set({ bar: null });
    };
    const scrolled = () => ui.set({ bar: null });
    const timer = window.setTimeout(() => document.addEventListener('pointerdown', close, true), 0);
    window.addEventListener('scroll', scrolled, true);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener('pointerdown', close, true);
      window.removeEventListener('scroll', scrolled, true);
    };
  }, [bar]);
  if (!bar) return null;
  const words = bar.words;
  const mine = words
    ? (all.marks[bar.id] ?? []).find((each) => keyOf(each) === keyOf(words))?.emoji
    : (all.reactions[bar.id] ?? []).find((each) => each.by === 'he')?.emoji;
  const done = () => ui.set({ bar: null });
  return createPortal(
    <div ref={el} role="toolbar" data-point-bar="" className="fixed z-[60] flex w-max max-w-[calc(100vw-16px)] flex-col rounded-lg border border-edge bg-popover shadow-elevation-2">
      <div className={`flex items-center justify-between px-1 ${bar.emojisOnly ? '' : 'border-b border-border'}`}>
        {QUICK.map((emoji) => (
          <button
            key={emoji}
            type="button"
            className="grid size-10 place-items-center rounded-full text-xl leading-none"
            aria-pressed={emoji === mine}
            aria-label={emoji}
            onClick={() => {
              if (words) lab.markWords(bar.id, { ...words, emoji });
              else lab.react(bar.id, emoji, 'he');
              done();
            }}
            // The same drawing as on the bubble, standing still.
            ref={(el) => {
              const drawing = el?.firstElementChild as HTMLElement | null | undefined;
              if (drawing && drawing.dataset.dressed === undefined) {
                drawing.dataset.dressed = '';
                dress(drawing, emoji, false);
              }
            }}
            dangerouslySetInnerHTML={{ __html: glyph(emoji, 26) }}
          />
        ))}
        <button type="button" className="grid size-10 place-items-center rounded-full text-muted" aria-label={WORD.more} onClick={() => ui.set({ bar: null, more: bar.id, moreWords: words ?? null })}>
          <SmilePlus className="size-4" aria-hidden="true" />
        </button>
      </div>
      {bar.emojisOnly ? null : (
        <div className="flex items-center">
          <button
            type="button"
            className={ITEM}
            onClick={() => {
              lab.setDraft({ id: bar.id, text: null });
              done();
            }}
          >
            <TextQuote className="size-3.5 text-muted" aria-hidden="true" />
            {WORD.quote}
          </button>
          <span className="h-5 w-px bg-border" />
          <button
            type="button"
            className={ITEM}
            onClick={() => {
              const text = lab.get().messages.find((each) => each.id === bar.id)?.text ?? '';
              void navigator.clipboard?.writeText(text).catch(() => undefined);
              done();
            }}
          >
            <Copy className="size-3.5 text-muted" aria-hidden="true" />
            {WORD.copy}
          </button>
        </div>
      )}
    </div>,
    document.body,
  );
}

function MoreEmojis() {
  const state = useSyncExternalStore(ui.subscribe, ui.get);
  const all = useSyncExternalStore(lab.subscribe, lab.get);
  const id = state.more;
  const words = state.moreWords;
  return (
    <Dialog open={Boolean(id)} onOpenChange={(open) => (!open ? ui.set({ more: null, moreWords: null }) : undefined)}>
      <DialogContent mobileSheetHeight="tall" closeLabel={WORD.close} aria-describedby={undefined} className="flex flex-col gap-3 overflow-hidden md:h-[32rem] md:max-w-md">
        <DialogHeader>
          <DialogTitle className="text-sm">{WORD.more}</DialogTitle>
        </DialogHeader>
        <div className="flex min-h-0 flex-1 flex-col">
          {id ? (
            <BotEmojiCatalog
              current={(words ? (all.marks[id] ?? []).find((each) => keyOf(each) === keyOf(words))?.emoji : (all.reactions[id] ?? []).find((each) => each.by === 'he')?.emoji) ?? null}
              columns={8}
              onPick={(emoji) => {
                if (words) lab.markWords(id, { ...words, emoji });
                else lab.react(id, emoji, 'he');
                ui.set({ more: null, moreWords: null });
              }}
            />
          ) : null}
        </div>
      </DialogContent>
    </Dialog>
  );
}

/** Inside the lab's room: the pills, the quotes, the bars, the jump and the way back. */
export function PointLayer({ partner }: { partner: { name: string; avatar: BotAvatarSpec | null } }) {
  const anchor = useRef<HTMLSpanElement>(null);
  const navigate = useNavigate();
  const location = useLocation();
  const path = useRef(location.pathname);
  path.current = location.pathname;
  const state = useSyncExternalStore(ui.subscribe, ui.get);
  // The page's own jump: it goes to the message, loads around it when it is far, and marks its row.
  useEffect(() => {
    goTo = (id: string) => navigate({ pathname: path.current, search: `?msg=${encodeURIComponent(id)}` }, { replace: true });
    return () => {
      goTo = () => {};
    };
  }, [navigate]);
  useLayoutEffect(() => {
    const root = anchor.current?.closest<HTMLElement>('[data-seen-room]');
    if (!root) return;
    const memory: Memory = { first: true, pills: new Map(), eyesAt: null, flown: null, words: new Map() };
    // The set's drawings are made ready as the page opens, so that what stands there stands as a drawing.
    for (const emoji of Object.keys(FILES)) void prepare(emoji);
    let working = false;
    const observer = new MutationObserver(() => sync());
    // A bubble with his marks gets another width (the page marks the row it jumped to): lines and chips follow its text.
    const watched = new WeakSet<Element>();
    const sizes = new ResizeObserver(() => sync());
    const sync = () => {
      if (working) return;
      working = true;
      observer.disconnect();
      try {
        apply(root, lab.get(), memory, partner);
        // The quoted message stands on the page: its words light up, once.
        const flash = ui.get().flash;
        const parts = flash ? partsOf(root, flash.id) : null;
        if (flash && parts) {
          ui.set({ flash: null });
          if (flash.text) window.setTimeout(() => lightUp(parts, flash.text!), 380);
        }
      } finally {
        observer.observe(root, { childList: true, subtree: true });
        working = false;
      }
      for (const holder of root.querySelectorAll<HTMLElement>('[data-words-lines]')) {
        const bubble = holder.parentElement;
        if (!bubble || watched.has(bubble)) continue;
        watched.add(bubble);
        sizes.observe(bubble);
      }
    };
    sync();
    const stop = lab.subscribe(sync);
    const stopUi = ui.subscribe(sync);
    // The shipped selection bar is put on the page when words are selected.
    const bars = new MutationObserver(() => {
      for (const bar of document.querySelectorAll<HTMLElement>('body > [role="toolbar"]:not([data-point-bar])')) dressToolbar(bar);
    });
    bars.observe(document.body, { childList: true });
    const remember = () => {
      picked = selectionPick() ?? picked;
    };
    document.addEventListener('selectionchange', remember);
    // For the scripted walk: select some words of a named message, as a finger would.
    (window as unknown as { __pointSelect?: (key: string, words: string) => boolean }).__pointSelect = (key, words) => {
      const id = root.querySelector<HTMLElement>(`[data-point-case="${key}"]`)?.dataset.messageId;
      const parts = id ? partsOf(root, id) : null;
      if (!parts) return false;
      const letters = lettersOf(parts.bubble);
      const want = words.replace(/\s+/g, '');
      const from = wordsOf(letters).indexOf(want);
      if (from < 0) return false;
      const range = document.createRange();
      range.setStart(letters[from].node, letters[from].at);
      const last = letters[from + want.length - 1];
      range.setEnd(last.node, last.at + 1);
      const selection = window.getSelection();
      selection?.removeAllRanges();
      selection?.addRange(range);
      document.dispatchEvent(new Event('selectionchange'));
      return true;
    };
    // A plain tap on a bubble brings the two rows, without selecting anything.
    const tap = (event: MouseEvent) => {
      if (!(event.target instanceof Element) || event.target.closest('a, button, input, textarea, summary, img, video, [role="button"], [data-point-quote], [data-point-pill], [data-words-mark]')) return;
      if (!window.getSelection()?.isCollapsed) return;
      const hit = bubbleOf(event.target);
      if (!hit) return;
      // His marked words and their emoji are one thing to the finger: a tap on either lights the passage and
      // brings its emojis. (A link inside the words was let through above: it opens.)
      const spot = spotAt(hit.parts.bubble, event.clientX, event.clientY);
      if (spot) {
        openWords(hit.id, spot.key, hit.parts.bubble.querySelector<HTMLElement>(`:scope > [data-words-corner="${spot.key}"]`), hit.parts.bubble);
        return;
      }
      if (closed && closed.id === hit.id && performance.now() - closed.at < 600) return;
      barAt(hit.id, hit.parts);
    };
    root.addEventListener('click', tap);
    // With a mouse: the pointer over the words or over their emoji shows that both belong together.
    const fine = window.matchMedia('(hover: hover) and (pointer: fine)');
    let hot: { bubble: HTMLElement; key: string } | null = null;
    const cool = () => {
      if (!hot) return;
      for (const el of hot.bubble.querySelectorAll<HTMLElement>('[data-hot]')) delete el.dataset.hot;
      hot.bubble.style.cursor = '';
      hot = null;
    };
    const point = (event: MouseEvent) => {
      if (!fine.matches) return;
      const hit = event.target instanceof Element && !event.target.closest('a') ? bubbleOf(event.target) : null;
      const spot = hit ? spotAt(hit.parts.bubble, event.clientX, event.clientY) : null;
      if (hot && (!hit || !spot || hot.key !== spot.key || hot.bubble !== hit.parts.bubble)) cool();
      if (!hit || !spot) return;
      hot = { bubble: hit.parts.bubble, key: spot.key };
      hit.parts.bubble.style.cursor = 'pointer';
      for (const el of hit.parts.bubble.querySelectorAll<HTMLElement>(`[data-words-of="${spot.key}"], [data-words-corner="${spot.key}"]`)) el.dataset.hot = '';
    };
    root.addEventListener('mousemove', point);
    root.addEventListener('mouseleave', cool);
    // A table scrolled sideways inside a bubble with his marks: the lines follow its words.
    const inside = (event: Event) => {
      if (event.target instanceof Element && event.target.closest('[data-message-bubble]')?.querySelector(':scope > [data-words-lines]')) sync();
    };
    root.addEventListener('scroll', inside, true);
    const stopHover = hoverButtons(root);
    window.addEventListener('resize', sync);
    return () => {
      observer.disconnect();
      sizes.disconnect();
      bars.disconnect();
      document.removeEventListener('selectionchange', remember);
      stop();
      stopUi();
      stopHover();
      root.removeEventListener('click', tap);
      root.removeEventListener('mousemove', point);
      root.removeEventListener('mouseleave', cool);
      root.removeEventListener('scroll', inside, true);
      window.removeEventListener('resize', sync);
    };
  }, [partner]);
  // The way back stands beside the page's own "to the latest".
  const back = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    const root = anchor.current?.closest<HTMLElement>('[data-seen-room]');
    const row = root?.querySelector('[data-message-id]');
    let scroller = row?.parentElement ?? null;
    while (scroller && scroller.scrollHeight <= scroller.clientHeight + 4) scroller = scroller.parentElement;
    const host = scroller?.parentElement;
    if (!host || !state.returnTo) return;
    const holder = document.createElement('div');
    holder.dataset.pointBack = '';
    host.appendChild(holder);
    back.current = holder;
    const made = createRoot(holder);
    const to = state.returnTo;
    // He scrolled back to where he was: the button has nothing left to do.
    let left = false;
    const watch = () => {
      const place = root?.querySelector(`[data-message-id="${CSS.escape(to)}"]`)?.getBoundingClientRect();
      const view = scroller!.getBoundingClientRect();
      const there = Boolean(place && place.bottom > view.top + 40 && place.top < view.bottom - 40);
      if (!there) left = true;
      else if (left) ui.set({ returnTo: null });
    };
    scroller!.addEventListener('scroll', watch, { passive: true });
    made.render(
      <Button
        type="button"
        variant="secondary"
        size="icon"
        aria-label={WORD.back}
        className="motion-pop-in absolute bottom-3 left-1/2 size-9 -translate-x-[calc(50%+2.75rem)] rounded-full bg-popover shadow-elevation-2 hover:bg-popover active:bg-popover"
        onClick={() => {
          ui.set({ returnTo: null });
          goTo(to);
        }}
      >
        <Undo2 className="size-4" />
      </Button>,
    );
    return () => {
      scroller!.removeEventListener('scroll', watch);
      // Not while React is at work on the page.
      window.setTimeout(() => {
        made.unmount();
        holder.remove();
      }, 0);
      holder.style.display = 'none';
    };
  }, [state.returnTo]);
  return (
    <>
      <span ref={anchor} hidden />
      <BubbleBar />
      <MoreEmojis />
    </>
  );
}

// ----- The strip above the page -----

export interface PartnerActs {
  /** Its answers, in turn. */
  answers: string[];
  /** A message of his to answer when it answers an older one, and the words it picks. */
  older: () => { id: string } | null;
  sentence: () => { id: string; text: string } | null;
}

export function PointStrip({ own, acts, sights }: { own: string[]; acts: PartnerActs; sights: { key: string; label: string }[] }) {
  const state = useSyncExternalStore(lab.subscribe, lab.get);
  const dark = new URLSearchParams(window.location.search).get('theme') === 'dark';
  const turn = useRef(0);
  const said = useRef(0);
  const next = () => acts.answers[turn.current++ % acts.answers.length];
  const lastOfHis = () => [...state.messages].reverse().find((each) => each.author === 'user')?.id;
  const remember = (key: string, value: string) => {
    const query = new URLSearchParams(window.location.search);
    query.set(key, value);
    window.history.replaceState(null, '', `?${query.toString()}`);
  };
  return (
    <div data-agent-hidden="" className="flex shrink-0 flex-col gap-1.5 border-b border-border bg-background px-2 py-1.5">
      <div className="flex items-center gap-1 overflow-x-auto [scrollbar-width:none]">
        {(['corner', 'inline', 'edge'] as const).map((form) => (
          <button
            key={form}
            type="button"
            className={chip(state.form === form)}
            onClick={() => {
              lab.setForm(form);
              remember('form', { corner: 'c', inline: 'a', edge: 'b' }[form]);
            }}
          >
            {{ corner: '角上', inline: 'A 行内', edge: 'B 边上' }[form]}
          </button>
        ))}
        <span className="mx-1 h-3 w-px shrink-0 bg-border" />
        {sights.map((each) => (
          <button
            key={each.key}
            type="button"
            className={chip(false)}
            onClick={() => {
              const id = Object.entries(lab.get().cases).find(([, key]) => key === each.key)?.[0];
              const row = document.querySelector<HTMLElement>(`[data-point-case="${each.key}"]`);
              // A plain scroll: the page's own jump marks the row and narrows its bubble for a moment.
              if (row) row.scrollIntoView({ block: 'center', behavior: 'smooth' });
              else if (id) goTo(id);
            }}
          >
            {each.label}
          </button>
        ))}
        <button type="button" className={chip(false)} onClick={() => lab.clearWords()}>
          清空
        </button>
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
        <span className="shrink-0 text-xs text-muted">它</span>
        <button type="button" className={chip(false)} onClick={() => lab.answerTo(next(), lastOfHis())}>
          回最后一条
        </button>
        <button
          type="button"
          className={chip(false)}
          onClick={() => {
            const to = acts.older();
            if (to) lab.answerTo(next(), to.id);
          }}
        >
          回前面的
        </button>
        <button
          type="button"
          className={chip(false)}
          onClick={() => {
            const to = acts.sentence();
            if (to) lab.answerTo(next(), to.id, to.text);
          }}
        >
          引一句
        </button>
        <button
          type="button"
          className={chip(false)}
          onClick={() => {
            const id = lastOfHis();
            if (id) lab.react(id, '👍', 'it');
          }}
        >
          只表态
        </button>
        <span className="mx-1 h-3 w-px shrink-0 bg-border" />
        <button type="button" className={chip(false)} onClick={() => lab.say(own[said.current++ % own.length])}>
          我发一条
        </button>
        <span className="mx-1 h-3 w-px shrink-0 bg-border" />
        <span className="shrink-0 text-xs text-muted">眼睛</span>
        {(['noto', 'drawn'] as const).map((eyes) => (
          <button
            key={eyes}
            type="button"
            className={chip(state.eyes === eyes)}
            onClick={() => {
              lab.setEyes(eyes);
              remember('eyes', eyes);
            }}
          >
            {eyes === 'noto' ? '成套的' : '画的'}
          </button>
        ))}
      </div>
    </div>
  );
}
