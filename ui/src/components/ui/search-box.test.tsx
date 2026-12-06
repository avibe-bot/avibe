/* @vitest-environment jsdom */

import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createMemoryRouter, RouterProvider, useSearchParams } from 'react-router-dom';

import { SearchBox } from './search-box';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => (key === 'common.clear' ? 'Clear' : key) }),
}));

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function instrumentValue(input: HTMLInputElement) {
  const nativeValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!;
  const writes: Array<{ prev: string; next: string }> = [];
  Object.defineProperty(input, 'value', {
    configurable: true,
    get() {
      return nativeValue.get!.call(this);
    },
    set(next: string) {
      writes.push({ prev: nativeValue.get!.call(this), next });
      nativeValue.set!.call(this, next);
    },
  });
  return {
    writes,
    get: () => nativeValue.get!.call(input) as string,
    browserSet: (next: string) => nativeValue.set!.call(input, next),
    restore: () => {
      delete (input as { value?: string }).value;
    },
  };
}

function UrlBackedHarness() {
  const [searchParams, setSearchParams] = useSearchParams();
  const query = searchParams.get('q') ?? '';
  return (
    <SearchBox
      value={query}
      onValueChange={(next) => {
        setSearchParams(
          (prev) => {
            const updated = new URLSearchParams(prev);
            if (next) updated.set('q', next);
            else updated.delete('q');
            return updated;
          },
          { replace: true },
        );
      }}
      clearOnEscape
      shortcut="/"
      aria-label="Search URL"
    />
  );
}

describe('SearchBox IME composition and value flow', () => {
  it('preserves WebKit IME composition without overwriting input.value when backed by React Router search params, and restores on Back/Forward', async () => {
    const router = createMemoryRouter(
      [{ path: '/items', element: <UrlBackedHarness /> }],
      { initialEntries: ['/items'] },
    );
    render(<RouterProvider router={router} />);

    const input = screen.getByRole('textbox', { name: 'Search URL' }) as HTMLInputElement;
    const probe = instrumentValue(input);

    fireEvent(input, new CompositionEvent('compositionstart', { bubbles: true, data: '' }));
    for (const partial of ['n', 'ni', 'nih']) {
      probe.browserSet(partial);
      fireEvent(input, new CompositionEvent('compositionupdate', { bubbles: true, data: partial }));
      fireEvent(input, new InputEvent('input', { bubbles: true, data: partial, inputType: 'insertCompositionText', isComposing: true }));
      expect(probe.writes).toEqual([]);
      expect(probe.get()).toBe(partial);
      expect(router.state.location.search).toBe('');
    }

    // Escape during composition belongs to the IME, not SearchBox clearOnEscape.
    fireEvent.keyDown(input, { key: 'Escape', isComposing: true });
    expect(probe.get()).toBe('nih');

    // WebKit commit order: compositionupdate + input, then compositionend (no trailing input).
    probe.browserSet('你好');
    fireEvent(input, new CompositionEvent('compositionupdate', { bubbles: true, data: '你好' }));
    fireEvent(input, new InputEvent('input', { bubbles: true, data: '你好', inputType: 'insertCompositionText', isComposing: true }));
    fireEvent(input, new CompositionEvent('compositionend', { bubbles: true, data: '你好' }));

    expect(probe.get()).toBe('你好');
    await waitFor(() => expect(new URLSearchParams(router.state.location.search).get('q')).toBe('你好'));
    expect(probe.writes).toEqual([]);
    probe.restore();

    // Clear button appears when non-empty, clears both input and URL, and returns focus to the input.
    const clearButton = screen.getByRole('button', { name: 'Clear' });
    fireEvent.click(clearButton);
    expect(input.value).toBe('');
    expect(document.activeElement).toBe(input);
    await waitFor(() => expect(new URLSearchParams(router.state.location.search).get('q')).toBeNull());

    // Push a saved view, then navigate Back.
    await act(async () => {
      await router.navigate('/items?q=saved');
    });
    await waitFor(() => expect(input.value).toBe('saved'));
    await act(async () => {
      await router.navigate(-1);
    });
    await waitFor(() => expect(input.value).toBe(''));
  });

  it('supports Blink composition order, blur mid-composition, and clearOnEscape after commit', () => {
    const emitted: string[] = [];
    function LocalHarness() {
      const [val, setVal] = useState('');
      return (
        <SearchBox
          size="sm"
          value={val}
          onValueChange={(next) => {
            emitted.push(next);
            setVal(next);
          }}
          clearOnEscape
          aria-label="Local search"
        />
      );
    }

    render(<LocalHarness />);
    const input = screen.getByRole('textbox', { name: 'Local search' }) as HTMLInputElement;
    const probe = instrumentValue(input);

    // Blink order: compositionend followed by trailing input (isComposing: false).
    fireEvent(input, new CompositionEvent('compositionstart', { bubbles: true, data: '' }));
    probe.browserSet('zh');
    fireEvent(input, new InputEvent('input', { bubbles: true, data: 'zh', inputType: 'insertCompositionText', isComposing: true }));
    expect(emitted).toEqual([]);

    probe.browserSet('中文');
    fireEvent(input, new CompositionEvent('compositionend', { bubbles: true, data: '中文' }));
    fireEvent(input, new InputEvent('input', { bubbles: true, data: '中文', inputType: 'insertFromComposition', isComposing: false }));
    expect(probe.get()).toBe('中文');
    expect(probe.writes).toEqual([]);
    expect(emitted.at(-1)).toBe('中文');

    // Escape after composition clears the value.
    probe.restore();
    fireEvent.keyDown(input, { key: 'Escape' });
    expect(input.value).toBe('');
    expect(emitted.at(-1)).toBe('');

    // Blur while composing flushes the in-progress text.
    fireEvent(input, new CompositionEvent('compositionstart', { bubbles: true, data: '' }));
    fireEvent.change(input, { target: { value: 'abc' } });
    fireEvent.blur(input);
    expect(emitted.at(-1)).toBe('abc');

    // Safari reports keyCode 229 with isComposing: false on Escape ending a composition.
    fireEvent.keyDown(input, { key: 'Escape', keyCode: 229, isComposing: false });
    expect(input.value).toBe('abc');
  });

  it('adopts external value updates mid-composition and keeps newer drafts across delayed echoes', () => {
    const onValueChange = vi.fn();
    const { rerender } = render(
      <SearchBox value="" onValueChange={onValueChange} aria-label="Async search" />,
    );
    const input = screen.getByRole('textbox', { name: 'Async search' }) as HTMLInputElement;

    // Rapid typing before the parent has echoed the earlier value back.
    fireEvent.change(input, { target: { value: 'a' } });
    fireEvent.change(input, { target: { value: 'ab' } });
    expect(onValueChange).toHaveBeenNthCalledWith(1, 'a');
    expect(onValueChange).toHaveBeenNthCalledWith(2, 'ab');

    // Delayed echo of 'a' must not revert the newer draft 'ab'.
    rerender(<SearchBox value="a" onValueChange={onValueChange} aria-label="Async search" />);
    expect(input.value).toBe('ab');

    // Final echo of 'ab' settles cleanly.
    rerender(<SearchBox value="ab" onValueChange={onValueChange} aria-label="Async search" />);
    expect(input.value).toBe('ab');

    // External reset while composing replaces the in-progress draft.
    fireEvent(input, new CompositionEvent('compositionstart', { bubbles: true, data: '' }));
    fireEvent.change(input, { target: { value: 'abc' } });
    rerender(<SearchBox value="" onValueChange={onValueChange} aria-label="Async search" />);
    expect(input.value).toBe('');
  });
});
