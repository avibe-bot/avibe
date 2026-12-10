/* @vitest-environment jsdom */

// While DeferredMentionEditor is still loading, Composer must reserve the
// single-line editor's height (min-h-9, 36 px) inside its Suspense fallback so
// opening a chat does not shrink the transcript viewport after its initial
// pin-to-bottom.

import { lazy, type ComponentType } from 'react';
import { createInstance } from 'i18next';
import { act, cleanup, render, screen } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.hoisted(() => {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn().mockReturnValue({ matches: false }),
  });
});

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('../../lib/apiFetch', () => ({ apiFetch }));

const editorGate = vi.hoisted(() => {
  let resolveEditor: ((mod: { default: ComponentType<{ placeholder?: string }> }) => void) | null = null;
  const promise = new Promise<{ default: ComponentType<{ placeholder?: string }> }>((resolve) => {
    resolveEditor = resolve;
  });
  return {
    getPromise: () => promise,
    resolveWithStub: () => {
      resolveEditor?.({
        default: ({ placeholder }: { placeholder?: string }) => (
          <div role="textbox" aria-label={placeholder} />
        ),
      });
    },
  };
});

vi.mock('./deferredMentionEditor', () => ({
  DeferredMentionEditor: Object.assign(
    lazy(() => editorGate.getPromise()),
    { preload: vi.fn() },
  ),
}));

import { ToastProvider } from '../../context/ToastProvider';
import en from '../../i18n/en.json';
import { Composer, type ComposerProps } from './Composer';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

const renderMentionComposer = (props: Partial<ComposerProps> = {}) => render(
  <I18nextProvider i18n={i18n}>
    <ToastProvider>
      <Composer
        sessionId="ses-fallback"
        onSend={vi.fn()}
        onSearchAgents={vi.fn().mockResolvedValue([])}
        onSearchSessions={vi.fn().mockResolvedValue([])}
        {...props}
      />
    </ToastProvider>
  </I18nextProvider>,
);

beforeEach(() => {
  apiFetch.mockReset().mockResolvedValue({
    ok: true,
    json: async () => ({ available: true, max_file_bytes: 10_000_000 }),
  });
});

afterEach(cleanup);

describe('Composer DeferredMentionEditor Suspense fallback', () => {
  it('reserves min-h-9 height with an out-of-flow placeholder while the editor chunk is pending, then swaps to the editor', async () => {
    const customPlaceholder = 'Write a reply…';
    renderMentionComposer({ layout: 'stacked', placeholder: customPlaceholder });

    expect(screen.queryByRole('textbox')).toBeNull();

    const placeholderEl = screen.getByText(customPlaceholder);
    const slot = placeholderEl.parentElement;
    expect(slot).not.toBeNull();
    expect(slot?.getAttribute('aria-hidden')).toBe('true');
    expect(slot?.className).toContain('min-h-9');
    expect(slot?.className).toContain('flex-1');
    expect(placeholderEl.className).toContain('absolute');

    await act(async () => {
      editorGate.resolveWithStub();
      await editorGate.getPromise();
    });

    expect(await screen.findByRole('textbox', { name: customPlaceholder })).toBeTruthy();
  });
});
