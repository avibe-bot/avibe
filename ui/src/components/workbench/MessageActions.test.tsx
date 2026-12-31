// @vitest-environment jsdom
// Where the bar of a message stands: near the finger, and always between the title bar and the input box.
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { MessageMark, WorkbenchMessage } from '../../context/ApiContext';
import { keyOf } from '../../lib/reactions';
import { MessageActions } from './MessageActions';

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

const [WIDTH, HEIGHT] = [260, 84];
const message = { id: 'm', author: 'agent', type: 'result', platform: 'avibe', text: 'words' } as WorkbenchMessage;
const WORDS = { emoji: '👍', by: 'user', mine: true, text: 'words', nth: 0 } as MessageMark;
let boxes: Record<string, { top: number; bottom: number; left: number; right: number }>;

beforeEach(() => {
  vi.stubGlobal('innerWidth', 390);
  vi.stubGlobal('innerHeight', 844);
  // The title bar ends at 103, the input box begins at 730.
  boxes = { chat: { top: 103, bottom: 730, left: 0, right: 390 }, bubble: { top: 300, bottom: 344, left: 16, right: 220 } };
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function box(this: HTMLElement) {
    return { top: 0, bottom: 0, left: 0, right: 0, ...boxes[this.dataset.testid ?? ''] } as DOMRect;
  });
  vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockReturnValue(WIDTH);
  vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockReturnValue(HEIGHT);
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const tap = (x: number, y: number, marked?: string) => {
  cleanup();
  const scroller = { current: null as HTMLDivElement | null };
  render(
    <>
      <div ref={scroller} data-testid="chat">
        <div data-message-id="m"><div data-message-bubble="" data-testid="bubble">words{marked && <i data-word-line={marked} data-testid="line" />}</div></div>
      </div>
      <MessageActions scrollRef={scroller} messageById={new Map([['m', marked ? { ...message, marks: [WORDS] } : message]])} pickFor={null} onPickFor={vi.fn()} onQuote={vi.fn()} onReact={vi.fn()} />
    </>,
  );
  fireEvent.click(screen.getByTestId('bubble'), { clientX: x, clientY: y });
  const { top, left } = screen.getByRole('toolbar').style;
  return { top: Number.parseFloat(top), left: Number.parseFloat(left) };
};

// Designer, 2026-12-31: standing by itself it would be a sign of a message that waits.
it('shows the arrow of a message he can take back only with the pointer over it', () => {
  vi.stubGlobal('matchMedia', () => ({ matches: true }));
  const scroller = { current: null as HTMLDivElement | null };
  render(
    <>
      <div ref={scroller} data-testid="chat">
        <div data-message-id="m" data-testid="row"><div data-message-bubble="" data-testid="bubble">words</div></div>
        <div data-testid="empty" />
      </div>
      <MessageActions scrollRef={scroller} messageById={new Map([['m', message]])} pickFor={null} onPickFor={vi.fn()} onTakeBack={{ ids: new Set(['m']), run: vi.fn() }} />
    </>,
  );
  const arrow = () => document.querySelector('[data-beside-take-back]');
  expect(arrow()).toBeNull();
  fireEvent.mouseOver(screen.getByTestId('bubble'));
  expect(arrow()).not.toBeNull();
  fireEvent.mouseOver(arrow()!);
  expect(arrow()).not.toBeNull();
  fireEvent.mouseOver(screen.getByTestId('empty'));
  expect(arrow()).toBeNull();
});

describe('the bar of a message', () => {
  it('stands above a short one, wherever that is tapped', () => {
    for (const y of [301, 322, 343]) expect(tap(118, y).top).toBe(300 - 8 - HEIGHT);
  });

  it('covers no word of one that is wholly in view, unless its ends are far from the finger', () => {
    boxes.bubble = { top: 300, bottom: 480, left: 16, right: 374 };
    for (const y of [301, 390, 479]) expect(tap(195, y).top).toBe(300 - 8 - HEIGHT);
    // High in the chat: under it.
    boxes.bubble = { top: 115, bottom: 295, left: 16, right: 374 };
    for (const y of [116, 200, 294]) expect(tap(195, y).top).toBe(295 + 8);
    boxes.bubble = { top: 220, bottom: 700, left: 16, right: 374 };
    expect(tap(195, 420).top).toBe(220 - 8 - HEIGHT);
    expect(tap(195, 460).top).toBe(460 - 56 - 8 - HEIGHT);
  });

  it('stands just over the finger on one longer than the screen, and just under it where that has no room', () => {
    boxes.bubble = { top: -900, bottom: 1_500, left: 16, right: 374 };
    expect(tap(195, 420).top).toBe(420 - 56 - 8 - HEIGHT);
    expect(tap(195, 715).top).toBe(715 - 56 - 8 - HEIGHT);
    expect(tap(195, 120).top).toBe(120 + 56 + 8);
  });

  it.each([['begins', 200, 2_000], ['ends', -1_500, 640]])('stands beside the end in view where a long one %s', (_name, top, bottom) => {
    boxes.bubble = { top, bottom, left: 16, right: 374 };
    for (let y = Math.max(104, top); y <= Math.min(729, bottom); y += 5) {
      const bar = tap(195, y).top;
      expect(bar).toBeGreaterThanOrEqual(103 + 8);
      expect(bar + HEIGHT).toBeLessThanOrEqual(730 - 8);
      expect(bar + HEIGHT <= y - 8 || bar >= y + 8).toBe(true);
    }
  });

  it('goes under the first line of the chat and over the last one', () => {
    boxes.bubble = { top: 115, bottom: 159, left: 16, right: 220 };
    expect(tap(100, 130).top).toBe(159 + 8);
    boxes.bubble = { top: 675, bottom: 719, left: 16, right: 220 };
    expect(tap(100, 700).top).toBe(675 - 8 - HEIGHT);
  });

  it('stays off the title bar, the input box and the finger with the keyboard open', () => {
    vi.stubGlobal('innerHeight', 425);
    boxes.chat.bottom = 340;
    boxes.bubble = { top: -900, bottom: 1_500, left: 16, right: 374 };
    for (let y = 104; y < 340; y += 3) {
      const bar = tap(195, y).top;
      expect(bar).toBeGreaterThanOrEqual(103 + 8);
      expect(bar + HEIGHT).toBeLessThanOrEqual(340 - 8);
      expect(y < bar || y > bar + HEIGHT).toBe(true);
    }
  });

  it('stays over a keyboard that lies over the page, and off the finger there', () => {
    // Safari: the page is as tall as before, moved up a little; the chat still reaches down behind the keyboard.
    vi.stubGlobal('visualViewport', Object.assign(new EventTarget(), { offsetTop: 120, height: 260 }));
    boxes.bubble = { top: -900, bottom: 1_500, left: 16, right: 374 };
    for (let y = 121; y < 380; y += 3) {
      const bar = tap(195, y).top;
      expect(bar).toBeGreaterThanOrEqual(120 + 8);
      expect(bar + HEIGHT).toBeLessThanOrEqual(380 - 8);
      expect(y < bar || y > bar + HEIGHT).toBe(true);
    }
  });

  it('gives up its gap before it lies over the input box', () => {
    boxes.chat.bottom = 103 + HEIGHT + 5;
    boxes.bubble = { top: -900, bottom: 1_500, left: 16, right: 374 };
    const bar = tap(195, 150).top;
    expect(bar).toBeGreaterThanOrEqual(103);
    expect(bar + HEIGHT).toBeLessThanOrEqual(boxes.chat.bottom);
  });

  it('is centred on the finger, and held inside the chat', () => {
    boxes.bubble = { top: 300, bottom: 344, left: 16, right: 374 };
    expect([tap(200, 320).left, tap(20, 320).left, tap(370, 320).left]).toEqual([200 - WIDTH / 2, 8, 390 - WIDTH - 8]);
    // On a desktop the sidebar and an open panel stand beside the chat.
    vi.stubGlobal('innerWidth', 1_280);
    Object.assign(boxes.chat, { left: 260, right: 960 });
    boxes.bubble = { top: 300, bottom: 344, left: 292, right: 940 };
    expect([tap(300, 320).left, tap(930, 320).left]).toEqual([260 + 8, 960 - WIDTH - 8]);
  });

  it('stands at the part in view when the press names no point', () => {
    boxes.bubble = { top: -900, bottom: 1_500, left: 16, right: 374 };
    expect(tap(0, 0)).toEqual({ top: 103 + 56 + 8, left: 8 });
  });

  it('stands under the last line of marked words, and over them where the input box would be', () => {
    boxes.bubble = { top: -900, bottom: 1_500, left: 16, right: 374 };
    boxes.line = { top: 400, bottom: 422, left: 40, right: 200 };
    expect(tap(60, 410, keyOf(WORDS))).toEqual({ top: 422 + 8, left: 200 - WIDTH / 2 });
    boxes.line = { top: 650, bottom: 672, left: 40, right: 200 };
    expect(tap(60, 660, keyOf(WORDS)).top).toBe(650 - 8 - HEIGHT);
    // No room beside them: the end away from the words, also when the keyboard pressed them and named no point.
    vi.stubGlobal('innerHeight', 330);
    boxes.chat.bottom = 300;
    boxes.line = { top: 196, bottom: 290, left: 40, right: 200 };
    expect(tap(60, 280, keyOf(WORDS)).top).toBe(103 + 8);
  });

  describe('while it is open', () => {
    const bar = () => screen.queryByRole('toolbar');
    const top = () => Number.parseFloat(bar()!.style.top);
    const long = (from: number) => ({ top: from, bottom: from + 2_400, left: 16, right: 374 });

    it('goes along with the words when his tap closes the keyboard, and stays', () => {
      boxes.chat.bottom = 436;
      boxes.bubble = long(-900);
      expect(tap(186, 223).top).toBe(223 + 56 + 8);
      // The chat stood at its end: it gets higher, and its words move down by what the keyboard took.
      boxes.chat.bottom = 730;
      boxes.bubble = long(-900 + 294);
      fireEvent(window, new Event('resize'));
      expect(top()).toBe(223 + 294 - 56 - 8 - HEIGHT);
      boxes.bubble = long(-900 + 280);
      fireEvent.scroll(screen.getByTestId('chat'));
      expect(top()).toBe(223 + 280 - 56 - 8 - HEIGHT);
    });

    it('stays when the page had its new size before the tap was told, and only scrolls after it', () => {
      boxes.bubble = long(-900);
      tap(186, 420);
      boxes.bubble = long(-700);
      fireEvent.scroll(screen.getByTestId('chat'));
      expect(top()).toBe(620 - 56 - 8 - HEIGHT);
      fireEvent.scroll(window);
      expect(top()).toBe(620 - 56 - 8 - HEIGHT);
    });

    it('stays in Safari too: the chat gets its height back without a word, and the page is moved back later', () => {
      const viewport = Object.assign(new EventTarget(), { offsetTop: 150, height: 250, scale: 1 });
      let sized = () => {};
      vi.stubGlobal('visualViewport', viewport);
      vi.stubGlobal('ResizeObserver', class { constructor(told: () => void) { sized = told; } observe() {} disconnect() {} });
      boxes.chat.bottom = 400;
      boxes.bubble = long(-900);
      expect(tap(186, 223).top).toBe(223 + 56 + 8);
      viewport.height = 694;
      boxes.chat.bottom = 730;
      sized();
      expect(top()).toBe(223 + 56 + 8);
      viewport.offsetTop = 0;
      boxes.bubble = long(-900 + 150);
      fireEvent(viewport, new Event('scroll'));
      expect(top()).toBe(373 - 56 - 8 - HEIGHT);
    });

    it('goes when the words he touched are out of view, or their bubble is gone', () => {
      boxes.bubble = long(-900);
      tap(186, 420);
      boxes.bubble = long(-900 - 360);
      fireEvent.scroll(screen.getByTestId('chat'));
      expect(bar()).toBeNull();
      boxes.bubble = long(-900);
      tap(186, 420);
      screen.getByTestId('bubble').remove();
      fireEvent.scroll(screen.getByTestId('chat'));
      expect(bar()).toBeNull();
    });

    it('opens from a button at the very edge of the chat, whose middle is out of view', () => {
      let sized = () => {};
      vi.stubGlobal('ResizeObserver', class { constructor(told: () => void) { sized = told; } observe() {} disconnect() {} });
      boxes.bubble = long(70);
      tap(186, 90);
      sized(); // As a browser does once, in the first frame.
      expect(bar()).not.toBeNull();
    });

    it('goes when the marked words it is for are no longer there', () => {
      boxes.bubble = long(-900);
      boxes.line = { top: 400, bottom: 422, left: 40, right: 200 };
      tap(60, 410, keyOf(WORDS));
      screen.getByTestId('line').remove();
      fireEvent.scroll(screen.getByTestId('chat'));
      expect(bar()).toBeNull();
    });

    it('keeps to the part in view for a press that named no point', () => {
      boxes.bubble = long(-900);
      tap(0, 0);
      boxes.bubble = long(-600);
      fireEvent.scroll(screen.getByTestId('chat'));
      expect(top()).toBe(103 + 56 + 8);
    });

    it('goes with the wheel, a key that scrolls, a press beside it, and a chat that gets narrower or is zoomed', () => {
      const viewport = Object.assign(new EventTarget(), { offsetTop: 0, height: 844, scale: 1 });
      vi.stubGlobal('visualViewport', viewport);
      const ends: (() => void)[] = [
        () => fireEvent.wheel(screen.getByTestId('chat')),
        () => fireEvent.keyDown(screen.getByTestId('chat'), { key: 'PageDown' }),
        () => fireEvent.pointerDown(screen.getByTestId('chat')),
        () => { boxes.chat.right = 300; fireEvent(window, new Event('resize')); },
        () => { viewport.scale = 2; fireEvent(viewport, new Event('resize')); },
      ];
      boxes.bubble = long(-900);
      for (const end of ends) {
        tap(186, 420);
        expect(bar()).not.toBeNull();
        end();
        expect(bar()).toBeNull();
      }
    });

    it('stays while its own buttons are used by key or wheel', () => {
      tap(118, 322);
      const button = screen.getAllByRole('button')[0];
      fireEvent.wheel(button);
      fireEvent.keyDown(button, { key: ' ' });
      expect(bar()).not.toBeNull();
    });
  });
});
