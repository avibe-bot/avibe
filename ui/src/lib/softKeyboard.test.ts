/* @vitest-environment jsdom */

import { afterEach, describe, expect, it, vi } from 'vitest';

// Closing the on-screen keyboard after a send: only where one is open. The device
// is set up before the module loads, as the app meets it.

class FakeViewport extends EventTarget {
  height = 844;
  offsetTop = 0;
  scale = 1;
}

async function load({ touch }: { touch: boolean }) {
  vi.resetModules();
  Object.defineProperty(navigator, 'maxTouchPoints', { configurable: true, value: touch ? 5 : 0 });
  const viewport = new FakeViewport();
  Object.defineProperty(window, 'visualViewport', { configurable: true, value: viewport });
  const keyboard = await import('./softKeyboard');
  return { ...keyboard, viewport };
}

const field = () => {
  const textarea = document.createElement('textarea');
  document.body.append(textarea);
  textarea.focus();
  return textarea;
};

afterEach(() => {
  document.body.replaceChildren();
  Reflect.deleteProperty(navigator, 'maxTouchPoints');
  Reflect.deleteProperty(window, 'visualViewport');
});

describe('dismissSoftKeyboard', () => {
  it('blurs the focused field while a soft keyboard is open', async () => {
    const { dismissSoftKeyboard, viewport } = await load({ touch: true });
    const textarea = field();
    viewport.height = 500;
    viewport.dispatchEvent(new Event('resize'));

    expect(dismissSoftKeyboard()).toBe(true);
    expect(document.activeElement).not.toBe(textarea);
  });

  it('keeps the field focused on a touch screen typing on a hardware keyboard', async () => {
    const { dismissSoftKeyboard } = await load({ touch: true });
    const textarea = field();

    expect(dismissSoftKeyboard()).toBe(false);
    expect(document.activeElement).toBe(textarea);
  });

  it('keeps the field focused on a desktop', async () => {
    const { dismissSoftKeyboard, viewport } = await load({ touch: false });
    const textarea = field();
    // A desktop window made shorter is not a keyboard.
    viewport.height = 500;
    viewport.dispatchEvent(new Event('resize'));

    expect(dismissSoftKeyboard()).toBe(false);
    expect(document.activeElement).toBe(textarea);
  });

  it('leaves a focused button alone', async () => {
    const { dismissSoftKeyboard, viewport } = await load({ touch: true });
    const textarea = field();
    viewport.height = 500;
    viewport.dispatchEvent(new Event('resize'));
    const button = document.createElement('button');
    document.body.append(button);
    button.focus();

    expect(dismissSoftKeyboard()).toBe(false);
    expect(document.activeElement).toBe(button);
    expect(textarea).not.toBe(document.activeElement);
  });
});

describe('carried keyboard input handoff', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('carries typed text and Shift+Enter newlines on a desktop inside a full-window shield and blocks plain Enter', async () => {
    const { carrySoftKeyboard, takeCarriedKeyboard, isKeyboardCarried } = await load({ touch: false });

    carrySoftKeyboard({ targetKey: '__new_1' });
    expect(isKeyboardCarried()).toBe(true);
    const shield = document.querySelector<HTMLElement>('[data-keyboard-carrier-shield="true"]')!;
    const carrier = document.activeElement as HTMLTextAreaElement;
    expect(shield).toBeTruthy();
    expect(carrier.tagName).toBe('TEXTAREA');
    expect(shield.contains(carrier)).toBe(true);

    carrier.value = 'first line\nsecond line';

    // Window bubble shortcuts must not hear keys typed into the carried textarea.
    const windowKey = vi.fn();
    window.addEventListener('keydown', windowKey);
    const plainEnter = new KeyboardEvent('keydown', { key: 'Enter', cancelable: true, bubbles: true });
    carrier.dispatchEvent(plainEnter);
    expect(plainEnter.defaultPrevented).toBe(true);
    expect(windowKey).not.toHaveBeenCalled();

    const shiftEnter = new KeyboardEvent('keydown', { key: 'Enter', shiftKey: true, cancelable: true, bubbles: true });
    carrier.dispatchEvent(shiftEnter);
    expect(shiftEnter.defaultPrevented).toBe(false);
    expect(windowKey).not.toHaveBeenCalled();
    window.removeEventListener('keydown', windowKey);

    let received: string | null = null;
    const result = takeCarriedKeyboard((text) => { received = text; }, { targetKey: '__new_1' });

    expect(result.taken).toBe(true);
    expect(received).toBe('first line\nsecond line');
    expect(isKeyboardCarried()).toBe(false);
    expect(document.querySelector('[data-keyboard-carrier-shield="true"]')).toBeNull();
  });

  it('clears a lingering selection inside an old contenteditable editor before focusing the carrier', async () => {
    const { carrySoftKeyboard, abandonCarriedKeyboard } = await load({ touch: false });
    const oldEditor = document.createElement('div');
    oldEditor.setAttribute('contenteditable', 'true');
    oldEditor.textContent = 'old';
    document.body.append(oldEditor);
    const range = document.createRange();
    range.selectNodeContents(oldEditor.firstChild!);
    range.collapse(false);
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    expect(selection.rangeCount).toBe(1);

    const removeAllRanges = vi.spyOn(selection, 'removeAllRanges');
    carrySoftKeyboard({ targetKey: '__new_1' });

    expect(removeAllRanges).toHaveBeenCalledTimes(1);
    expect(oldEditor.contains(selection.anchorNode)).toBe(false);
    expect((document.activeElement as HTMLElement).tagName).toBe('TEXTAREA');
    abandonCarriedKeyboard();
  });

  it('blocks clicks, drops, and pasted files on the shield so nothing reaches the old chat', async () => {
    const { carrySoftKeyboard, takeCarriedKeyboard } = await load({ touch: false });
    const docClick = vi.fn();
    const docDrop = vi.fn();
    const docPaste = vi.fn();
    document.body.addEventListener('click', docClick);
    document.body.addEventListener('drop', docDrop);
    document.body.addEventListener('paste', docPaste);

    carrySoftKeyboard({ targetKey: '__new_1' });
    const shield = document.querySelector<HTMLElement>('[data-keyboard-carrier-shield="true"]')!;
    const carrier = document.activeElement as HTMLTextAreaElement;

    const clickEv = new MouseEvent('click', { bubbles: true, cancelable: true });
    shield.dispatchEvent(clickEv);
    expect(clickEv.defaultPrevented).toBe(true);
    expect(docClick).not.toHaveBeenCalled();

    const pastedFile = new File(['img'], 'shot.png', { type: 'image/png' });
    const pasteEvent = new Event('paste', { bubbles: true, cancelable: true }) as ClipboardEvent;
    Object.defineProperty(pasteEvent, 'clipboardData', { value: { files: [pastedFile], items: [] } });
    carrier.dispatchEvent(pasteEvent);
    expect(pasteEvent.defaultPrevented).toBe(true);
    expect(docPaste).not.toHaveBeenCalled();

    const droppedFile = new File(['doc'], 'notes.txt', { type: 'text/plain' });
    const dropEvent = new Event('drop', { bubbles: true, cancelable: true }) as DragEvent;
    Object.defineProperty(dropEvent, 'dataTransfer', { value: { types: ['Files'], files: [droppedFile] } });
    shield.dispatchEvent(dropEvent);
    expect(dropEvent.defaultPrevented).toBe(true);
    expect(docDrop).not.toHaveBeenCalled();

    let received: string | null = null;
    takeCarriedKeyboard((text) => { received = text; }, { targetKey: '__new_1' });
    expect(received).toBe('');
    document.body.removeEventListener('click', docClick);
    document.body.removeEventListener('drop', docDrop);
    document.body.removeEventListener('paste', docPaste);
  });

  it('waits for an active Chinese IME composition to finish before handing over text and focus', async () => {
    const { carrySoftKeyboard, takeCarriedKeyboard, isKeyboardCarried } = await load({ touch: false });
    const destination = document.createElement('textarea');
    document.body.append(destination);

    carrySoftKeyboard({ targetKey: '__new_1' });
    const carrier = document.activeElement as HTMLTextAreaElement;
    carrier.dispatchEvent(new CompositionEvent('compositionstart', { data: '' }));
    carrier.value = 'nihao';

    let received: string | null = null;
    const { taken } = takeCarriedKeyboard((text) => {
      received = text;
      destination.focus();
    }, { targetKey: '__new_1' });

    expect(taken).toBe(true);
    expect(received).toBeNull();
    expect(document.activeElement).toBe(carrier);
    expect(isKeyboardCarried()).toBe(true);

    // Escape belonging to the IME cancels composition, not the carrier.
    const imeEsc = new KeyboardEvent('keydown', { key: 'Escape', isComposing: true, cancelable: true, bubbles: true });
    carrier.dispatchEvent(imeEsc);
    expect(isKeyboardCarried()).toBe(true);

    carrier.value = '你好';
    carrier.dispatchEvent(new CompositionEvent('compositionend', { data: '你好' }));
    expect(received).toBe('你好');
    expect(document.activeElement).toBe(destination);
    expect(isKeyboardCarried()).toBe(false);
    expect(document.querySelector('[data-keyboard-carrier-shield="true"]')).toBeNull();
  });

  it('does not drop a waiting Chinese composition after 3 s, and delivers the words once when composition ends', async () => {
    vi.useFakeTimers();
    const { carrySoftKeyboard, takeCarriedKeyboard, isKeyboardCarried } = await load({ touch: false });
    const destination = document.createElement('textarea');
    document.body.append(destination);
    const onAbandon = vi.fn();

    carrySoftKeyboard({ targetKey: '__new_1', onAbandon });
    const carrier = document.activeElement as HTMLTextAreaElement;
    carrier.dispatchEvent(new CompositionEvent('compositionstart', { data: '' }));
    carrier.value = 'woxiangxieyijuhua';

    const handoff = vi.fn((text: string) => {
      destination.value = text;
      destination.focus();
    });
    const { taken } = takeCarriedKeyboard(handoff, { targetKey: '__new_1' });
    expect(taken).toBe(true);

    // 4 s pass while the user is still choosing a long Chinese phrase: timer must not discard it.
    vi.advanceTimersByTime(4_000);
    expect(isKeyboardCarried()).toBe(true);
    expect(onAbandon).not.toHaveBeenCalled();
    expect(handoff).not.toHaveBeenCalled();

    carrier.value = '我想写一句话';
    carrier.dispatchEvent(new CompositionEvent('compositionend', { data: '我想写一句话' }));
    expect(handoff).toHaveBeenCalledTimes(1);
    expect(handoff).toHaveBeenCalledWith('我想写一句话');
    expect(destination.value).toBe('我想写一句话');
    expect(document.activeElement).toBe(destination);
    expect(onAbandon).not.toHaveBeenCalled();
    expect(isKeyboardCarried()).toBe(false);
    expect(document.querySelector('[data-keyboard-carrier-shield="true"]')).toBeNull();
  });

  it('preserves buffered text via onAbandon when leaving the page while a composition awaits hand-over', async () => {
    const { carrySoftKeyboard, takeCarriedKeyboard, abandonCarriedKeyboard, isKeyboardCarried } = await load({ touch: false });
    const onAbandon = vi.fn();
    const handoff = vi.fn();

    carrySoftKeyboard({ targetKey: '__new_1', onAbandon });
    const carrier = document.activeElement as HTMLTextAreaElement;
    carrier.dispatchEvent(new CompositionEvent('compositionstart', { data: '' }));
    carrier.value = '草稿';
    expect(takeCarriedKeyboard(handoff, { targetKey: '__new_1' }).taken).toBe(true);

    abandonCarriedKeyboard();

    expect(isKeyboardCarried()).toBe(false);
    expect(document.querySelector('[data-keyboard-carrier-shield="true"]')).toBeNull();
    expect(handoff).not.toHaveBeenCalled();
    expect(onAbandon).toHaveBeenCalledTimes(1);
    expect(onAbandon).toHaveBeenCalledWith('草稿');
  });

  it('releases the shield on plain Escape, browser Back, and after 3 s without losing typed text', async () => {
    vi.useFakeTimers();
    const { carrySoftKeyboard, isKeyboardCarried } = await load({ touch: false });
    const abandoned: string[] = [];

    // 1. Plain Escape releases shield and preserves typed text.
    carrySoftKeyboard({ targetKey: '__new_1', onAbandon: (text) => abandoned.push(text) });
    const first = document.activeElement as HTMLTextAreaElement;
    first.value = 'kept on escape';
    first.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true, bubbles: true }));
    expect(isKeyboardCarried()).toBe(false);
    expect(document.querySelector('[data-keyboard-carrier-shield="true"]')).toBeNull();
    expect(abandoned).toEqual(['kept on escape']);

    // 2. Real browser Back (popstate) releases shield and preserves typed text.
    carrySoftKeyboard({ targetKey: '__new_2', onAbandon: (text) => abandoned.push(text) });
    (document.activeElement as HTMLTextAreaElement).value = 'kept on back';
    window.dispatchEvent(new PopStateEvent('popstate'));
    expect(isKeyboardCarried()).toBe(false);
    expect(document.querySelector('[data-keyboard-carrier-shield="true"]')).toBeNull();
    expect(abandoned).toEqual(['kept on escape', 'kept on back']);

    // 3. 3 s timeout releases shield and preserves typed text.
    carrySoftKeyboard({ targetKey: '__new_3', onAbandon: (text) => abandoned.push(text) });
    (document.activeElement as HTMLTextAreaElement).value = 'kept on timeout';
    vi.advanceTimersByTime(2_999);
    expect(isKeyboardCarried()).toBe(true);
    vi.advanceTimersByTime(1);
    expect(isKeyboardCarried()).toBe(false);
    expect(document.querySelector('[data-keyboard-carrier-shield="true"]')).toBeNull();
    expect(abandoned).toEqual(['kept on escape', 'kept on back', 'kept on timeout']);
  });

  it('keeps focus on the carrier while the phone destination takes focus so the soft keyboard never blinks', async () => {
    const { carrySoftKeyboard, takeCarriedKeyboard } = await load({ touch: true });
    const destination = document.createElement('textarea');
    document.body.append(destination);

    carrySoftKeyboard({ targetKey: '__new_1' });
    const carrier = document.activeElement as HTMLTextAreaElement;
    carrier.value = 'hi';

    let activeDuringHandoff: Element | null = null;
    let connectedDuringHandoff = false;
    takeCarriedKeyboard((text) => {
      activeDuringHandoff = document.activeElement;
      connectedDuringHandoff = carrier.isConnected;
      destination.value = text;
      destination.focus();
    }, { targetKey: '__new_1' });

    expect(activeDuringHandoff).toBe(carrier);
    expect(connectedDuringHandoff).toBe(true);
    expect(document.activeElement).toBe(destination);
    expect(destination.value).toBe('hi');
    expect(carrier.isConnected).toBe(false);
    expect(document.querySelector('[data-keyboard-carrier-shield="true"]')).toBeNull();
  });

  it('does not dump carried text into an unrelated destination and preserves it via onAbandon', async () => {
    const { carrySoftKeyboard, takeCarriedKeyboard, isKeyboardCarried } = await load({ touch: false });
    const abandoned: string[] = [];

    carrySoftKeyboard({ targetKey: '__new_1', onAbandon: (text) => abandoned.push(text) });
    (document.activeElement as HTMLTextAreaElement).value = 'for product';

    const handoff = vi.fn();
    const result = takeCarriedKeyboard(handoff, { targetKey: 'ses_other' });
    expect(result.taken).toBe(false);
    expect(handoff).not.toHaveBeenCalled();
    expect(isKeyboardCarried()).toBe(false);
    expect(abandoned).toEqual(['for product']);
  });
});
