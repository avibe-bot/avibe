// @vitest-environment jsdom
import { createRef } from 'react';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { AT_HAND, atHand } from '../../lib/atHand';
import { Markdown } from '../ui/markdown';
import { SelectionQuoteToolbar } from './SelectionQuoteToolbar';
import { TodosContext } from './todo/TodosContext';
import { TodoStore } from './todo/todoStore';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const TEXT = 'Selected 中文消息 🌱';
const NEXT_TEXT = 'New selection 新消息';
const quote = vi.fn();
const ask = vi.fn();
const writeText = vi.fn().mockResolvedValue(undefined);
const defaultBounds = {
  top: 200,
  bottom: 236,
  left: 40,
  right: 340,
  width: 300,
  height: 36,
};

let selectionBounds = defaultBounds;
let selectionLineRects = [defaultBounds];
// Where the chat is seen, between its header and the composer.
let chatBounds = defaultBounds;
let coarsePointer = true;
const originalInnerHeight = window.innerHeight;
const originalInnerWidth = window.innerWidth;

class TestPointerEvent extends MouseEvent {
  pointerId: number;
  isPrimary: boolean;
  pointerType: string;

  constructor(type: string, init: PointerEventInit = {}) {
    super(type, init);
    this.pointerId = init.pointerId ?? 1;
    this.isPrimary = init.isPrimary ?? true;
    this.pointerType = init.pointerType ?? 'touch';
  }
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.clearAllMocks();
  coarsePointer = true;
  vi.stubGlobal('PointerEvent', TestPointerEvent);
  vi.stubGlobal('matchMedia', () => ({ matches: coarsePointer }));
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: 844 });
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: 390 });
  Object.defineProperty(Range.prototype, 'getBoundingClientRect', {
    configurable: true,
    value: () => selectionBounds,
  });
  Object.defineProperty(Range.prototype, 'getClientRects', {
    configurable: true,
    value: () => selectionLineRects,
  });
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function bounds(this: HTMLElement) {
    return (this.dataset.testid === 'chat' ? chatBounds : defaultBounds) as DOMRect;
  });
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: { writeText },
  });
  selectionBounds = defaultBounds;
  selectionLineRects = [defaultBounds];
  chatBounds = { ...defaultBounds, top: 0, bottom: 844 };
});

afterEach(() => {
  cleanup();
  window.getSelection()?.removeAllRanges();
  vi.clearAllTimers();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  Object.defineProperty(window, 'innerHeight', {
    configurable: true,
    value: originalInnerHeight,
  });
  Object.defineProperty(window, 'innerWidth', {
    configurable: true,
    value: originalInnerWidth,
  });
  Reflect.deleteProperty(Range.prototype, 'getBoundingClientRect');
  Reflect.deleteProperty(Range.prototype, 'getClientRects');
  Reflect.deleteProperty(navigator, 'clipboard');
});

function mountToolbar() {
  const containerRef = createRef<HTMLDivElement>();
  render(
    <>
      <div ref={containerRef} data-testid="chat">{TEXT}</div>
      <SelectionQuoteToolbar containerRef={containerRef} onQuote={quote} onAskInNew={ask} />
    </>,
  );
  selectContainer(containerRef.current!);
  return containerRef.current!;
}

const BUBBLE = 'Use **bold** now';

function mountBubble() {
  const containerRef = createRef<HTMLDivElement>();
  render(
    <>
      <div ref={containerRef}>
        <Markdown content={BUBBLE} />
        <Markdown content="Another bubble" />
      </div>
      <SelectionQuoteToolbar containerRef={containerRef} onQuote={quote} />
    </>,
  );
  return containerRef.current!;
}

// Nobody tells of a finger here: the selection has to stand still.
function settle() {
  fireEvent(document, new Event('selectionchange'));
  act(() => vi.advanceTimersByTime(1_500));
}

function selectContainer(container: HTMLDivElement) {
  const range = document.createRange();
  range.selectNodeContents(container);
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  settle();
}

function clearSelection() {
  window.getSelection()!.removeAllRanges();
  fireEvent(document, new Event('selectionchange'));
  act(() => vi.advanceTimersByTime(200));
}

const press = {
  pointerId: 1,
  isPrimary: true,
  pointerType: 'touch',
  button: 0,
  clientX: 100,
  clientY: 220,
};

describe('chat selection action gesture lifetime', () => {
  it.each([
    ['quote', quote],
    ['askInNew', ask],
  ] as const)('activates %s on a complete touch gesture', (action, consumer) => {
    mountToolbar();
    const button = screen.getByRole('button', { name: `chat.selection.${action}` });

    fireEvent.pointerDown(button, press);
    fireEvent.pointerUp(button, press);

    expect(consumer.mock.calls).toEqual([action === 'quote' ? [{ text: TEXT }, null] : [TEXT]]);
    expect(screen.queryByRole('toolbar')).toBeNull();
  });

  it('copies on a complete touch gesture and then dismisses', async () => {
    mountToolbar();
    const button = screen.getByRole('button', { name: 'chat.selection.copy' });

    await act(async () => {
      fireEvent.pointerDown(button, press);
      fireEvent.pointerUp(button, press);
      await Promise.resolve();
    });

    // No rendered Markdown under the selection: the plain text is copied, and
    // there is no bubble to select all of.
    expect(writeText).toHaveBeenCalledExactlyOnceWith(TEXT);
    expect(screen.queryByRole('button', { name: 'chat.selection.selectAll' })).toBeNull();
    expect(screen.queryByRole('toolbar')).not.toBeNull();
    act(() => vi.advanceTimersByTime(800));
    expect(screen.queryByRole('toolbar')).toBeNull();
  });

  it('quotes a mention by its name, and says whom it names', () => {
    const containerRef = createRef<HTMLDivElement>();
    render(
      <>
        <div ref={containerRef}>
          <div data-message-id="one"><div data-message-bubble="">
            Ask <span data-bot-mention="main">Cheese</span> or <span data-agent-mention="vibey">Vibey</span> in <span data-session-mention="sesabc1234567">A title</span>.
          </div></div>
        </div>
        <SelectionQuoteToolbar containerRef={containerRef} onQuote={quote} onAskInNew={ask} />
      </>,
    );
    selectContainer(containerRef.current!.querySelector<HTMLDivElement>('[data-message-bubble]')!);
    const button = screen.getByRole('button', { name: 'chat.selection.quote' });
    fireEvent.pointerDown(button, press);
    fireEvent.pointerUp(button, press);
    expect(quote.mock.calls).toEqual([[{ text: 'Ask Cheese or Vibey in A title.', source: 'Ask @<bot:main> or @<agent:vibey> in #<sesabc1234567>.', nth: 0 }, 'one']]);
  });

  it('hands over a table row by row and a list line by line, code as it stands, and nothing of the buttons', () => {
    const containerRef = createRef<HTMLDivElement>();
    render(
      <>
        <div ref={containerRef}>
          <div data-message-id="one"><div data-message-bubble="">
            <Markdown content={'Two **teas**:\n\n| Tea | Minutes |\n| --- | --- |\n| Green | two |\n\n- first\n- second\n\n```\nif hot:\n  wait\n```'} />
            <div data-message-marks="">👍</div>
          </div></div>
        </div>
        <SelectionQuoteToolbar containerRef={containerRef} onQuote={quote} />
      </>,
    );
    selectContainer(containerRef.current!.querySelector<HTMLDivElement>('[data-message-bubble]')!);
    fireEvent.click(screen.getByRole('button', { name: 'chat.selection.quote' }));
    expect(quote.mock.calls).toEqual([[{ text: 'Two teas:\nTea | Minutes\nGreen | two\nfirst\nsecond\nif hot:\n  wait', nth: 0 }, 'one']]);
  });

  it('offers the emojis he uses, and lets them be while it is up', () => {
    const containerRef = createRef<HTMLDivElement>();
    render(
      <>
        <div ref={containerRef}><div data-message-id="one"><div data-message-bubble=""><p>Fine. Or not?</p></div></div></div>
        <SelectionQuoteToolbar containerRef={containerRef} onReact={vi.fn()} />
      </>,
    );
    const words = () => containerRef.current!.querySelector('p') as unknown as HTMLDivElement;
    const row = () => Array.from(screen.getByRole('toolbar').querySelectorAll('button')).slice(0, 5).map((each) => each.getAttribute('aria-label'));
    selectContainer(words());
    act(() => atHand.take(['🔥', '👏', '👍', '❤️', '😂'], 1));
    selectContainer(words());
    expect(row()).toEqual([...AT_HAND]);
    clearSelection();
    selectContainer(words());
    expect(row()).toEqual(['🔥', '👏', '👍', '❤️', '😂']);
    atHand.clear();
  });

  it('says on which of the words of a message he puts an emoji', () => {
    const containerRef = createRef<HTMLDivElement>();
    const react = vi.fn();
    render(
      <>
        <div ref={containerRef}><div data-message-id="one"><div data-message-bubble=""><p>Fine. Or not?</p><p>Fine.</p></div></div></div>
        <SelectionQuoteToolbar containerRef={containerRef} onQuote={quote} onReact={react} />
      </>,
    );
    selectContainer(containerRef.current!.querySelectorAll('p')[1] as unknown as HTMLDivElement);
    for (const [name, emoji] of [['🎉', '🎉'], ['chat.react.more', null]] as const) {
      const button = screen.getByRole('button', { name });
      fireEvent.pointerDown(button, press);
      fireEvent.pointerUp(button, press);
      expect(react).toHaveBeenLastCalledWith('one', emoji, { text: 'Fine.', nth: 1 });
      selectContainer(containerRef.current!.querySelectorAll('p')[1] as unknown as HTMLDivElement);
    }
  });

  it('copies the Markdown the selection was rendered from', async () => {
    const container = mountBubble();
    const range = document.createRange();
    range.selectNodeContents(container.querySelector('.vr-markdown')!);
    window.getSelection()!.addRange(range);
    settle();

    await act(async () => {
      const button = screen.getByRole('button', { name: 'chat.selection.copy' });
      fireEvent.pointerDown(button, press);
      fireEvent.pointerUp(button, press);
      await Promise.resolve();
    });

    expect(writeText).toHaveBeenCalledExactlyOnceWith(BUBBLE);
  });

  it('copies no more of a bubble than is selected', async () => {
    const container = mountBubble();
    const strong = container.querySelector('strong')!;
    const range = document.createRange();
    range.setStart(strong.firstChild!, 0);
    range.setEnd(strong.nextSibling!, ' no'.length);
    window.getSelection()!.addRange(range);
    settle();

    await act(async () => {
      const button = screen.getByRole('button', { name: 'chat.selection.copy' });
      fireEvent.pointerDown(button, press);
      fireEvent.pointerUp(button, press);
      await Promise.resolve();
    });

    expect(writeText).toHaveBeenCalledExactlyOnceWith('**bold** no');
  });

  it('offers Copy for an image alone, which has Markdown but no text', async () => {
    const containerRef = createRef<HTMLDivElement>();
    const image = '![chart](/api/media/abc123)';
    render(
      <>
        <div ref={containerRef}>
          <Markdown content={`Intro.\n\n${image}`} />
        </div>
        <SelectionQuoteToolbar containerRef={containerRef} onQuote={quote} />
      </>,
    );
    const range = document.createRange();
    range.selectNode(containerRef.current!.querySelector('img')!);
    window.getSelection()!.addRange(range);
    settle();

    expect(screen.queryByRole('button', { name: 'chat.selection.quote' })).toBeNull();
    await act(async () => {
      const copy = screen.getByRole('button', { name: 'chat.selection.copy' });
      fireEvent.pointerDown(copy, press);
      fireEvent.pointerUp(copy, press);
      await Promise.resolve();
    });
    expect(writeText).toHaveBeenCalledExactlyOnceWith(image);
  });

  it('copies the whole bubble right after Select all, before the selection settles', async () => {
    const containerRef = createRef<HTMLDivElement>();
    const content = 'Use **bold** now.\n\nSecond paragraph.';
    render(
      <>
        <div ref={containerRef}>
          <Markdown content={content} />
        </div>
        <SelectionQuoteToolbar containerRef={containerRef} onQuote={quote} />
      </>,
    );
    const range = document.createRange();
    range.selectNodeContents(containerRef.current!.querySelector('strong')!);
    window.getSelection()!.addRange(range);
    settle();

    // Two clicks, with no time for the 150 ms settle between them.
    const selectAll = screen.getByRole('button', { name: 'chat.selection.selectAll' });
    fireEvent.pointerDown(selectAll, press);
    fireEvent.pointerUp(selectAll, press);
    await act(async () => {
      const copy = screen.getByRole('button', { name: 'chat.selection.copy' });
      fireEvent.pointerDown(copy, press);
      fireEvent.pointerUp(copy, press);
      await Promise.resolve();
    });

    expect(writeText).toHaveBeenCalledExactlyOnceWith(content);
  });

  it('consumes the touchend default after Select all without relying on pointerdown cancellation', () => {
    const container = mountBubble();
    const range = document.createRange();
    range.selectNodeContents(container.querySelector('strong')!);
    window.getSelection()!.addRange(range);
    settle();

    const button = screen.getByRole('button', { name: 'chat.selection.selectAll' });
    fireEvent.pointerDown(button, press);
    fireEvent.touchStart(button);
    fireEvent.pointerUp(button, press);
    // iOS processes the native tap after pointerup. Pointerdown.preventDefault
    // suppresses compatibility mouse events, not this touchend default action.
    const end = Object.assign(new Event('touchend', { bubbles: true, cancelable: true }), { touches: [] });
    fireEvent(button, end);
    expect(end.defaultPrevented).toBe(true);
    settle();
    expect(window.getSelection()!.toString()).toBe('Use bold now');
    expect(screen.queryByRole('toolbar')).not.toBeNull();

    // No sticky selection lock: a later user gesture may clear it normally.
    fireEvent.pointerDown(container, press);
    clearSelection();
    expect(screen.queryByRole('toolbar')).toBeNull();
  });

  it('does not consume touchend for an unactivated toolbar gesture', () => {
    mountToolbar();
    const button = screen.getByRole('button', { name: 'chat.selection.quote' });
    fireEvent.pointerDown(button, press);
    fireEvent.pointerUp(button, { ...press, clientX: 500 });
    const end = Object.assign(new Event('touchend', { bubbles: true, cancelable: true }), { touches: [] });
    fireEvent(button, end);
    expect(end.defaultPrevented).toBe(false);
    expect(quote).not.toHaveBeenCalled();
  });

  it('leaves a selection made after Copy in place', async () => {
    const container = mountToolbar();
    await act(async () => {
      const copy = screen.getByRole('button', { name: 'chat.selection.copy' });
      fireEvent.pointerDown(copy, press);
      fireEvent.pointerUp(copy, press);
      await Promise.resolve();
    });
    expect(writeText).toHaveBeenCalledOnce();

    container.textContent = NEXT_TEXT;
    selectContainer(container);
    act(() => vi.advanceTimersByTime(800));

    expect(window.getSelection()!.toString()).toBe(NEXT_TEXT);
    expect(screen.queryByRole('button', { name: 'chat.selection.quote' })).not.toBeNull();
  });

  it.each([
    ['in one bubble', 0, 'one'],
    ['in one bubble, up to the start of the next', 1, 'one'],
    ['across a whole other one', 2, null],
  ])('names the message when the words stand %s', (_, end, from) => {
    const containerRef = createRef<HTMLDivElement>();
    render(
      <>
        <div ref={containerRef}>
          {['one', 'two', 'three'].map((id) => (
            <div key={id} data-message-id={id}><div data-message-bubble=""><Markdown content={`Words of ${id}`} /></div></div>
          ))}
        </div>
        <SelectionQuoteToolbar containerRef={containerRef} onQuote={quote} />
      </>,
    );
    const words = (id: string) => screen.getByText(`Words of ${id}`).firstChild!;
    const range = document.createRange();
    range.setStart(words('one'), 0);
    if (end) range.setEnd(words(end === 1 ? 'two' : 'three'), 0);
    else range.setEnd(words('one'), 5);
    window.getSelection()!.removeAllRanges();
    window.getSelection()!.addRange(range);
    settle();
    fireEvent.click(screen.getByRole('button', { name: 'chat.selection.quote' }));
    expect(quote.mock.calls[0][1]).toBe(from);
  });

  it('selects the whole bubble on desktop and stays up over the new selection', async () => {
    coarsePointer = false;
    const container = mountBubble();
    const range = document.createRange();
    range.selectNodeContents(container.querySelector('strong')!);
    window.getSelection()!.addRange(range);
    settle();

    const selectAll = screen.getByRole('button', { name: 'chat.selection.selectAll' });
    fireEvent.pointerDown(selectAll, { ...press, pointerType: 'mouse' });
    fireEvent.pointerUp(selectAll, { ...press, pointerType: 'mouse' });
    settle();

    expect(window.getSelection()!.toString()).toBe('Use bold now');
    expect(screen.queryByRole('toolbar')).not.toBeNull();
    await act(async () => {
      const copy = screen.getByRole('button', { name: 'chat.selection.copy' });
      fireEvent.pointerDown(copy, { ...press, pointerType: 'mouse' });
      fireEvent.pointerUp(copy, { ...press, pointerType: 'mouse' });
      await Promise.resolve();
    });
    expect(writeText).toHaveBeenCalledExactlyOnceWith(BUBBLE);
  });

  it('keeps a complete gesture alive when the selection clears before release', () => {
    mountToolbar();
    const button = screen.getByRole('button', { name: 'chat.selection.quote' });

    fireEvent.pointerDown(button, press);
    clearSelection();
    fireEvent.pointerUp(button, press);

    expect(quote).toHaveBeenCalledExactlyOnceWith({ text: TEXT }, null);
    expect(screen.queryByRole('toolbar')).toBeNull();
  });

  it('recovers when iOS delivers pointerdown but never delivers an end event', () => {
    const container = mountToolbar();
    const button = screen.getByRole('button', { name: 'chat.selection.quote' });

    // iOS can route this touch to its native selection recognizer. The page
    // receives pointerdown, but no pointerup/cancel/lostpointercapture.
    fireEvent.pointerDown(button, press);
    clearSelection();
    act(() => vi.advanceTimersByTime(600));
    expect(screen.queryByRole('toolbar')).toBeNull();

    container.textContent = NEXT_TEXT;
    selectContainer(container);
    const nextButton = screen.getByRole('button', { name: 'chat.selection.quote' });
    fireEvent.pointerDown(nextButton, press);
    fireEvent.pointerUp(nextButton, press);

    expect(quote).toHaveBeenCalledExactlyOnceWith({ text: NEXT_TEXT }, null);
  });

  it('recomputes after a deferred press is released outside the button', () => {
    mountToolbar();
    const button = screen.getByRole('button', { name: 'chat.selection.quote' });

    fireEvent.pointerDown(button, press);
    clearSelection();
    fireEvent.pointerUp(button, { ...press, clientX: 500 });

    expect(quote).not.toHaveBeenCalled();
    expect(screen.queryByRole('toolbar')).toBeNull();
  });

  it('allows a long primary press to activate', () => {
    mountToolbar();
    const button = screen.getByRole('button', { name: 'chat.selection.quote' });

    fireEvent.pointerDown(button, press);
    act(() => vi.advanceTimersByTime(800));
    fireEvent.pointerUp(button, press);

    expect(quote).toHaveBeenCalledExactlyOnceWith({ text: TEXT }, null);
  });

  it('preserves a complete gesture across selectionchange', () => {
    mountToolbar();
    const button = screen.getByRole('button', { name: 'chat.selection.quote' });

    fireEvent.pointerDown(button, press);
    fireEvent(document, new Event('selectionchange'));
    fireEvent.pointerUp(button, press);

    expect(quote).toHaveBeenCalledExactlyOnceWith({ text: TEXT }, null);
  });

  it('cancels a pending recompute when a press defers selection clearing', () => {
    mountToolbar();
    const button = screen.getByRole('button', { name: 'chat.selection.quote' });

    fireEvent(document, new Event('selectionchange'));
    act(() => vi.advanceTimersByTime(50));
    fireEvent.pointerDown(button, press);
    window.getSelection()!.removeAllRanges();
    fireEvent(document, new Event('selectionchange'));

    act(() => vi.advanceTimersByTime(100));
    expect(screen.queryByRole('toolbar')).not.toBeNull();

    fireEvent.pointerUp(button, press);

    expect(quote).toHaveBeenCalledExactlyOnceWith({ text: TEXT }, null);
  });

  it.each([
    ['secondary button', { ...press, button: 2, isPrimary: false }],
    ['without a matching press', null],
  ])('does not activate %s', (_case, down) => {
    mountToolbar();
    const button = screen.getByRole('button', { name: 'chat.selection.quote' });

    if (down) fireEvent.pointerDown(button, down);
    fireEvent.pointerUp(button, press);

    expect(quote).not.toHaveBeenCalled();
  });

  it('does not activate when the pointer id or button does not match', () => {
    mountToolbar();
    const quoteButton = screen.getByRole('button', { name: 'chat.selection.quote' });
    const askButton = screen.getByRole('button', { name: 'chat.selection.askInNew' });

    fireEvent.pointerDown(quoteButton, press);
    fireEvent.pointerUp(quoteButton, { ...press, pointerId: 2 });
    expect(quote).not.toHaveBeenCalled();

    fireEvent.pointerDown(quoteButton, press);
    fireEvent.pointerUp(askButton, press);
    expect(quote).not.toHaveBeenCalled();
    expect(ask).not.toHaveBeenCalled();
  });

  it('does not reuse a press after a new gesture starts elsewhere', () => {
    mountToolbar();
    const button = screen.getByRole('button', { name: 'chat.selection.quote' });

    fireEvent.pointerDown(button, press);
    fireEvent.pointerDown(document.body, press);
    fireEvent.pointerUp(button, press);

    expect(quote).not.toHaveBeenCalled();
  });

  it('hides after a cleared selection while scrolling', () => {
    const container = mountToolbar();
    expect(screen.queryByRole('toolbar')).not.toBeNull();

    clearSelection();
    fireEvent.scroll(container);
    act(() => vi.advanceTimersByTime(200));

    expect(screen.queryByRole('toolbar')).toBeNull();
  });

  it('keeps the touch toolbar outside the selection-handle hit region above', () => {
    mountToolbar();
    const toolbar = screen.getByRole('toolbar');
    const top = Number.parseFloat(toolbar.getAttribute('style')!.match(/top:\s*([^;]+)/)![1]);

    expect(top + 36).toBeLessThanOrEqual(selectionLineRects[0].top - 44 - 8);
  });

  it('keeps the touch toolbar outside the selection-handle hit region below', () => {
    selectionBounds = { ...defaultBounds, top: 700, bottom: 736 };
    selectionLineRects = [selectionBounds];
    mountToolbar();
    const toolbar = screen.getByRole('toolbar');
    const top = Number.parseFloat(toolbar.getAttribute('style')!.match(/top:\s*([^;]+)/)![1]);

    expect(top).toBeGreaterThanOrEqual(selectionBounds.bottom + 44 + 8);
  });

  it('clamps a touch toolbar when the selection is above the viewport', () => {
    selectionBounds = { ...defaultBounds, top: -120, bottom: -84 };
    selectionLineRects = [selectionBounds];
    mountToolbar();
    const toolbar = screen.getByRole('toolbar');
    const top = Number.parseFloat(toolbar.getAttribute('style')!.match(/top:\s*([^;]+)/)![1]);

    expect(top).toBe(8);
  });

  it('clamps a touch toolbar when the selection is below the viewport', () => {
    selectionBounds = { ...defaultBounds, top: 900, bottom: 936 };
    selectionLineRects = [selectionBounds];
    mountToolbar();
    const toolbar = screen.getByRole('toolbar');
    const top = Number.parseFloat(toolbar.getAttribute('style')!.match(/top:\s*([^;]+)/)![1]);

    expect(top).toBe(800);
  });

  it.each([
    {
      name: 'first line is near the top and the last line is below the viewport',
      bounds: { top: 20, bottom: 1036, left: 40, right: 340, width: 300, height: 1016 },
      lines: [
        { top: 20, bottom: 56, left: 40, right: 340, width: 300, height: 36 },
        { top: 1000, bottom: 1036, left: 40, right: 340, width: 300, height: 36 },
      ],
    },
    {
      name: 'first line is above the viewport and the last line is near the bottom',
      bounds: { top: -120, bottom: 800, left: 40, right: 340, width: 300, height: 920 },
      lines: [
        { top: -120, bottom: -84, left: 40, right: 340, width: 300, height: 36 },
        { top: 764, bottom: 800, left: 40, right: 340, width: 300, height: 36 },
      ],
    },
    {
      name: 'both endpoint lines are visible with a safe middle band',
      bounds: { top: 80, bottom: 764, left: 40, right: 340, width: 300, height: 684 },
      lines: [
        { top: 80, bottom: 116, left: 40, right: 340, width: 300, height: 36 },
        { top: 728, bottom: 764, left: 40, right: 340, width: 300, height: 36 },
      ],
    },
  ])('avoids both endpoint hit regions when $name', ({ bounds, lines }) => {
    selectionBounds = bounds;
    selectionLineRects = lines;
    mountToolbar();
    const toolbar = screen.getByRole('toolbar');
    const top = Number.parseFloat(toolbar.getAttribute('style')!.match(/top:\s*([^;]+)/)![1]);

    for (const line of [lines[0], lines[lines.length - 1]]) {
      const outsideHitRegion = (
        top >= line.bottom + 44 + 8
        || top + 36 <= line.top - 44 - 8
      );
      expect(outsideHitRegion).toBe(true);
    }
  });

  // In the iPhone App the page runs up under the clock (59 px), the header (44) stands below it.
  describe('in the iPhone App, between the header and the composer', () => {
    const line = (top: number) => ({ ...defaultBounds, top, bottom: top + 22, left: 40, right: 340, width: 300, height: 22 });
    const place = (first: number, last: number) => {
      const lines = [line(first), line(last)];
      selectionBounds = { ...lines[0], bottom: lines[1].bottom, height: lines[1].bottom - first };
      selectionLineRects = lines;
      mountToolbar();
      return Number.parseFloat(screen.getByRole('toolbar').style.top);
    };
    beforeEach(() => {
      chatBounds = { ...defaultBounds, top: 103, bottom: 730 };
      const real = window.getComputedStyle.bind(window);
      vi.spyOn(window, 'getComputedStyle').mockImplementation((el, pseudo) => (
        el.getAttribute('role') === 'toolbar' ? { scrollMarginTop: '59px' } as CSSStyleDeclaration : real(el, pseudo)
      ));
    });

    it.each([
      ['begins above the visible chat and ends in it', -900, 480],
      ['begins in the chat and ends below it', 300, 1_500],
      ['fills all of it and more', -900, 1_500],
      ['lies wholly above it', -200, -100],
      ['lies wholly below it', 900, 1_000],
    ])('keeps the toolbar in the visible chat when the selection %s', (_name, first, last) => {
      const top = place(first, last);
      expect(top).toBeGreaterThanOrEqual(103);
      expect(top + 36).toBeLessThanOrEqual(730);
    });

    it('goes below a line high in the chat, and never over the header', () => {
      expect(place(200, 200)).toBe(200 - 36 - 44 - 8);
      cleanup();
      expect(place(198, 198)).toBe(198 + 22 + 44 + 8);
    });

    it('goes above a line low in the chat, and never over the composer', () => {
      expect(place(612, 612)).toBe(612 + 22 + 44 + 8);
      cleanup();
      expect(place(700, 700)).toBe(700 - 36 - 44 - 8);
    });

    it('goes over the composer only where the handles leave no button within reach in the chat', () => {
      // The keyboard is open: the App makes the page that much shorter.
      Object.defineProperty(window, 'innerHeight', { configurable: true, value: 425 });
      chatBounds = { ...defaultBounds, top: 103, bottom: 340 };
      const top = place(150, 310);
      expect(top).toBe(425 - 36 - 8);
      expect(top).toBeGreaterThanOrEqual(310 + 22 + 44);
    });

    it('never goes behind a keyboard that lies over the page', () => {
      // Safari: the window stays as tall as it was, only the visual viewport shrinks.
      vi.stubGlobal('visualViewport', { offsetTop: 40, height: 385 });
      chatBounds = { ...defaultBounds, top: 103, bottom: 340 };
      const top = place(150, 310);
      expect(top).toBeGreaterThanOrEqual(40 + 8);
      expect(top + 36).toBeLessThanOrEqual(425 - 8);
    });

    it('stays in the chat where a button there is just clear of the handles', () => {
      chatBounds = { ...defaultBounds, top: 103, bottom: 340 };
      // 111 to 147 ends 46 px above the line: out of the handle's reach of 44, if not by the usual gap.
      expect(place(193, 193)).toBe(193 + 22 + 44 + 8);
      cleanup();
      chatBounds = { ...defaultBounds, top: 103, bottom: 290 };
      expect(place(193, 193)).toBe(111);
    });

    it('flips below for a mouse too, before it would reach the header', () => {
      coarsePointer = false;
      expect(place(154, 154)).toBe(154 + 22 + 8);
      cleanup();
      expect(place(155, 155)).toBe(155 - 36 - 8);
    });
  });

  // Rects WebKit reports for a one-line selection that starts in bold text
  // ("**v6**：…"): the bold rect sits a fraction of a pixel lower than the
  // regular-text rect after it. Offsets place the line in each viewport half.
  it.each([
    ['below', 0],
    ['above', -258],
  ] as const)('places a one-line mixed-font selection %s its line, not at the viewport edge', (side, shift) => {
    const first = { top: 458.060546875 + shift, bottom: 474.548828125 + shift, left: 50.59375, right: 67.95361328125 };
    const last = { top: 458.046875 + shift, bottom: 474.53125 + shift, left: 67.59375, right: 259.59375 };
    selectionLineRects = [first, last].map((rect) => ({
      ...rect,
      width: rect.right - rect.left,
      height: rect.bottom - rect.top,
    }));
    selectionBounds = {
      top: last.top,
      bottom: first.bottom,
      left: first.left,
      right: last.right,
      width: last.right - first.left,
      height: first.bottom - last.top,
    };
    mountToolbar();
    const toolbar = screen.getByRole('toolbar');
    const top = Number.parseFloat(toolbar.getAttribute('style')!.match(/top:\s*([^;]+)/)![1]);

    expect(top).toBeCloseTo(
      side === 'below' ? first.bottom + 44 + 8 : last.top - 36 - 44 - 8,
    );
    for (const line of selectionLineRects) {
      expect(top >= line.bottom + 44 + 8 || top + 36 <= line.top - 44 - 8).toBe(true);
    }
  });

  it('keeps desktop placement at the original selection gap', () => {
    coarsePointer = false;
    selectionBounds = { ...defaultBounds, top: 80, bottom: 116 };
    selectionLineRects = [selectionBounds];
    mountToolbar();
    const toolbar = screen.getByRole('toolbar');
    const top = Number.parseFloat(toolbar.getAttribute('style')!.match(/top:\s*([^;]+)/)![1]);

    expect(top).toBe(36);
  });

  it('flips below on a desktop when the words begin behind the header', () => {
    coarsePointer = false;
    chatBounds = { ...defaultBounds, top: 96, bottom: 730 };
    selectionBounds = { ...defaultBounds, top: 88, bottom: 132, height: 44 };
    selectionLineRects = [{ ...selectionBounds, bottom: 110 }, { ...selectionBounds, top: 110 }];
    mountToolbar();
    expect(Number.parseFloat(screen.getByRole('toolbar').style.top)).toBe(132 + 8);
  });

  it('leaves the words in sight in a small window, at the end of the chat away from them', () => {
    coarsePointer = false;
    chatBounds = { ...defaultBounds, top: 48, bottom: 144 };
    selectionBounds = { ...defaultBounds, top: 94, bottom: 116, height: 22 };
    selectionLineRects = [selectionBounds];
    mountToolbar();
    expect(Number.parseFloat(screen.getByRole('toolbar').style.top)).toBe(48 + 8);
  });

  it('stays in the chat on a desktop when words that are all in view leave no room beside them', () => {
    coarsePointer = false;
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 500 });
    chatBounds = { ...defaultBounds, top: 40, bottom: 455 };
    selectionBounds = { ...defaultBounds, top: 50, bottom: 452, height: 402 };
    selectionLineRects = [{ ...selectionBounds, bottom: 72 }, { ...selectionBounds, top: 430 }];
    mountToolbar();
    expect(Number.parseFloat(screen.getByRole('toolbar').style.top)).toBe(40 + 8);
  });

  it.each([
    ['quote', () => quote],
    ['askInNew', () => ask],
  ] as const)('activates %s from a click alone, as assistive technology sends', (action, consumer) => {
    mountToolbar();
    fireEvent.click(screen.getByRole('button', { name: `chat.selection.${action}` }));
    expect(consumer().mock.calls).toEqual([action === 'quote' ? [{ text: TEXT }, null] : [TEXT]]);
  });

  it('selects the whole bubble from a click alone', () => {
    coarsePointer = false;
    const containerRef = createRef<HTMLDivElement>();
    render(
      <>
        <div ref={containerRef}><Markdown content={BUBBLE} /></div>
        <SelectionQuoteToolbar containerRef={containerRef} onQuote={quote} />
      </>,
    );
    const range = document.createRange();
    range.selectNodeContents(containerRef.current!.querySelector('strong')!);
    window.getSelection()!.addRange(range);
    settle();

    fireEvent.click(screen.getByRole('button', { name: 'chat.selection.selectAll' }));

    expect(window.getSelection()!.toString()).toBe('Use bold now');
  });

  it('runs once for a pointer activation and the click that follows it', async () => {
    // Copy keeps the toolbar mounted, so the following click reaches the button.
    mountToolbar();
    const button = screen.getByRole('button', { name: 'chat.selection.copy' });
    await act(async () => {
      fireEvent.pointerDown(button, press);
      fireEvent.pointerUp(button, press);
      fireEvent.click(button);
      await Promise.resolve();
    });
    expect(writeText).toHaveBeenCalledExactlyOnceWith(TEXT);
  });

  it.each(['Enter', ' '])('preserves %s keyboard activation', (key) => {
    mountToolbar();
    fireEvent.keyDown(screen.getByRole('button', { name: 'chat.selection.quote' }), { key });
    expect(quote).toHaveBeenCalledExactlyOnceWith({ text: TEXT }, null);
  });

  it.each([['a topic', 'main', 'Release'], ['an ordinary chat', null, null]])('in %s, switches the selection toolbar to-do button to Cross off with the dashed-check icon when the selected passage is already a to-do', (_where, partner, topic) => {
    coarsePointer = false;
    const containerRef = createRef<HTMLDivElement>();
    const store = new TodoStore();
    const existingTodo = {
      id: 'm_1:1',
      message_id: 'm_1',
      n: 1,
      session_id: 'top_1',
      partner,
      topic,
      kind: 'message' as const,
      line: 'Selected 中文消息 🌱',
      words: { text: TEXT, nth: 0, of: 1, stands: true },
      hurry: null,
      by: { kind: 'me' as const },
      at: '2026-12-28T12:00:00.000Z',
      answered_at: null,
    };
    const addTodo = vi.fn();
    const strikeTodo = vi.fn();
    const todoPlace = { sessionId: 'top_1', partner, topic, title: 'Release', readOnly: false };

    const renderWithStore = () => (
      <TodosContext.Provider
        value={{
          store,
          canManageTodos: true,
          addTodo,
          strikeTodo,
          putBackTodo: () => {},
          setTodoHurry: () => {},
          answerEnding: () => Promise.resolve(null),
          setKeep: () => {},
          unkeepWithUndo: () => {},
          refreshTodos: () => {},
          refreshKeeps: () => {},
        }}
      >
        <div ref={containerRef}>
          <div data-message-id="m_1">
            <div data-message-bubble="">{TEXT}</div>
          </div>
        </div>
        <SelectionQuoteToolbar containerRef={containerRef} todoPlace={todoPlace} />
      </TodosContext.Provider>
    );

    store.seed({ todos: [], todosStatus: 'loaded', todosLoadedOnce: true });
    const { rerender } = render(renderWithStore());
    const bubble = containerRef.current!.querySelector('[data-message-bubble]')!;
    const selectBubbleText = () => {
      const range = document.createRange();
      range.selectNodeContents(bubble);
      const sel = window.getSelection()!;
      sel.removeAllRanges();
      sel.addRange(range);
      settle();
    };

    selectBubbleText();
    expect(document.querySelector('[data-selection-todo]')?.textContent).toContain('todo.add');
    expect(document.querySelector('[data-selection-todo] [data-todo-icon="add"]')).toBeTruthy();

    fireEvent.click(document.querySelector('[data-selection-todo]')!);
    expect(addTodo).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ sessionId: 'top_1', partner, topic, title: 'Release' }));
    selectBubbleText();

    act(() => store.seed({ todos: [existingTodo], todosStatus: 'loaded', todosLoadedOnce: true }));
    rerender(renderWithStore());
    expect(document.querySelector('[data-selection-todo]')?.textContent).toContain('todo.cross');
    expect(document.querySelector('[data-selection-todo] [data-todo-icon="cross"]')).toBeTruthy();

    fireEvent.click(document.querySelector('[data-selection-todo]')!);
    expect(strikeTodo).toHaveBeenCalledExactlyOnceWith(existingTodo);
    expect(addTodo).toHaveBeenCalledOnce();
  });
});

// Owner, 2026-12-29: the toolbar comes when the finger or the mouse button is let go, never before.
describe('the toolbar comes at the release', () => {
  const start = (coarse: boolean) => {
    coarsePointer = coarse;
    const containerRef = createRef<HTMLDivElement>();
    render(
      <>
        <div ref={containerRef}>{TEXT}</div>
        <SelectionQuoteToolbar containerRef={containerRef} onQuote={quote} />
      </>,
    );
    const words = containerRef.current!.firstChild!;
    return {
      words,
      select: (from: number, to: number) => {
        window.getSelection()!.setBaseAndExtent(words, from, words, to);
        fireEvent(document, new Event('selectionchange'));
      },
    };
  };
  const wait = (ms: number) => act(() => vi.advanceTimersByTime(ms));
  const shown = () => screen.queryByRole('toolbar') !== null;
  const mouse = (type: 'pointerDown' | 'pointerMove', on: Node, buttons: number) => (
    fireEvent[type](on, { pointerType: 'mouse', button: 0, buttons })
  );
  it('waits for the mouse button through a pause, and a new drag hides it at once', () => {
    const { words, select } = start(false);
    mouse('pointerDown', words, 1);
    select(0, 4);
    wait(1_400);
    expect(shown()).toBe(false);
    fireEvent.mouseUp(words, { detail: 1 });
    wait(0);
    expect(shown()).toBe(true);

    mouse('pointerDown', words, 1);
    select(2, 5);
    expect(shown()).toBe(false);
    wait(1_400);
    expect(shown()).toBe(false);
    fireEvent.mouseUp(words, { detail: 1 });
    wait(0);
    expect(shown()).toBe(true);
  });

  it('is not lost when nobody reports the release of the mouse', () => {
    const { words, select } = start(false);
    mouse('pointerDown', words, 1);
    select(0, 4);
    mouse('pointerMove', words, 1);
    wait(1_000);
    expect(shown()).toBe(false);
    mouse('pointerMove', words, 0);
    wait(0);
    expect(shown()).toBe(true);
  });

  it('comes when the selection stands still long enough with the button down, and goes with the next move', () => {
    const { words, select } = start(false);
    mouse('pointerDown', words, 1);
    select(0, 4);
    wait(1_500);
    expect(shown()).toBe(true);
    select(0, 5);
    expect(shown()).toBe(false);
    wait(1_400);
    expect(shown()).toBe(false);
  });

  it('follows the keyboard as before, without going away in between', () => {
    const { words, select } = start(false);
    fireEvent.keyDown(words, { key: 'ArrowRight', shiftKey: true });
    select(0, 4);
    wait(150);
    expect(shown()).toBe(true);
    select(0, 5);
    expect(shown()).toBe(true);
  });

  it("waits for a finger's lift through a pause, and shows it right after", () => {
    const { words, select } = start(true);
    fireEvent.touchStart(words, { touches: [{ identifier: 1 }] });
    wait(500);
    select(0, 2);
    wait(1_400);
    select(0, 5);
    wait(1_400);
    expect(shown()).toBe(false);
    fireEvent.touchEnd(words, { touches: [] });
    // iOS writes its last range just after the lift.
    wait(5);
    select(0, 6);
    wait(60);
    expect(shown()).toBe(true);
  });

  it('comes in the end when the lift of a finger was lost', () => {
    const { words, select } = start(true);
    fireEvent.touchStart(words, { touches: [{ identifier: 1 }] });
    select(0, 4);
    wait(1_400);
    expect(shown()).toBe(false);
    wait(100);
    expect(shown()).toBe(true);
  });

  it('stays as it is when it came by standing still and the finger is then let go', () => {
    const { words, select } = start(true);
    fireEvent.touchStart(words, { touches: [{ identifier: 1 }] });
    select(0, 4);
    wait(1_500);
    const toolbar = screen.getByRole('toolbar');
    fireEvent.touchEnd(words, { touches: [] });
    fireEvent(document, new Event('selectionchange'));
    expect(screen.queryByRole('toolbar')).toBe(toolbar);
    wait(200);
    expect(screen.queryByRole('toolbar')).toBe(toolbar);
  });

  it('hides at once under a handle, whose lift only stillness tells', () => {
    const { words, select } = start(true);
    select(0, 4);
    wait(1_500);
    fireEvent.touchStart(words, { touches: [{ identifier: 1 }] });
    select(0, 5);
    expect(shown()).toBe(false);
    wait(1_400);
    select(0, 6);
    wait(1_400);
    expect(shown()).toBe(false);
    wait(100);
    expect(shown()).toBe(true);
  });

  it.each([['document', () => document], ['window', () => window]] as const)('shows it at once when the App tells the lift of a handle on the %s', (_where, on) => {
    const { words, select } = start(true);
    select(0, 4);
    wait(1_500);
    fireEvent.touchStart(words, { touches: [{ identifier: 1 }] });
    select(0, 5);
    wait(1_000);
    expect(shown()).toBe(false);
    fireEvent(on(), new Event('avibe:native:selection.lift'));
    select(0, 6);
    wait(60);
    expect(shown()).toBe(true);
  });

  it('does not take a drag that begins right after a tap for the end of that tap', () => {
    const { words, select } = start(true);
    fireEvent.touchStart(words, { touches: [{ identifier: 1 }] });
    fireEvent.touchEnd(words, { touches: [] });
    wait(50);
    // Android takes the finger away from the page as it begins to select.
    fireEvent.touchStart(words, { touches: [{ identifier: 2 }] });
    wait(300);
    fireEvent.touchCancel(words, { touches: [] });
    select(0, 2);
    wait(1_400);
    expect(shown()).toBe(false);
    wait(100);
    expect(shown()).toBe(true);
    // A handle there tells the page nothing at all.
    select(0, 3);
    wait(400);
    select(0, 4);
    wait(1_400);
    expect(shown()).toBe(false);
  });

  it('is not put off by a second finger', () => {
    const { words, select } = start(true);
    fireEvent.touchStart(words, { touches: [{ identifier: 1 }] });
    select(0, 2);
    fireEvent.touchStart(words, { touches: [{ identifier: 1 }, { identifier: 2 }] });
    select(0, 4);
    fireEvent.touchEnd(words, { touches: [{ identifier: 1 }] });
    wait(200);
    expect(shown()).toBe(false);
    fireEvent.touchEnd(words, { touches: [] });
    wait(60);
    expect(shown()).toBe(true);
  });

  it('leaves the keyboard free after a ctrl-click and after a lost lift', () => {
    const { words, select } = start(false);
    fireEvent.pointerDown(words, { pointerType: 'mouse', button: 0, buttons: 1, ctrlKey: true });
    fireEvent.keyDown(words, { key: 'ArrowRight', shiftKey: true });
    select(0, 2);
    wait(150);
    expect(shown()).toBe(true);
    fireEvent.touchStart(words, { touches: [{ identifier: 1 }] });
    fireEvent.keyDown(words, { key: 'ArrowRight', shiftKey: true });
    select(0, 3);
    wait(150);
    expect(shown()).toBe(true);
  });

  it('hides a toolbar whose words went away under a press, when the next press comes', () => {
    const { words, select } = start(false);
    select(0, 4);
    wait(150);
    const button = screen.getByRole('button', { name: 'chat.selection.copy' });
    fireEvent.pointerDown(button, { ...press, pointerType: 'mouse' });
    window.getSelection()!.removeAllRanges();
    fireEvent(document, new Event('selectionchange'));
    expect(shown()).toBe(true);
    mouse('pointerDown', words, 1);
    expect(shown()).toBe(false);
  });

  it('takes a press on other words for a new one, not for a handle', () => {
    const { words, select } = start(true);
    select(0, 2);
    wait(1_500);
    fireEvent.touchStart(words, { touches: [{ identifier: 1 }] });
    select(4, 6);
    wait(1_400);
    expect(shown()).toBe(false);
    fireEvent.touchEnd(words, { touches: [] });
    wait(60);
    expect(shown()).toBe(true);
  });
});
