/** @vitest-environment jsdom */

import { createInstance } from 'i18next';
import { act, cleanup, render, screen } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import en from '../../i18n/en.json';
import { MainBotHoldOverlay, LazyMainBotHoldActiveOverlay, type HoldView } from './MainBotVoice';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

class FakeVisualViewport extends EventTarget {
  offsetTop = 0;
  height = 812;
  addSpy = vi.fn();
  removeSpy = vi.fn();

  override addEventListener(type: string, listener: EventListenerOrEventListenerObject | null, options?: boolean | AddEventListenerOptions) {
    this.addSpy(type, listener, options);
    super.addEventListener(type, listener, options);
  }

  override removeEventListener(type: string, listener: EventListenerOrEventListenerObject | null, options?: boolean | EventListenerOptions) {
    this.removeSpy(type, listener, options);
    super.removeEventListener(type, listener, options);
  }
}

const makeHold = (overrides: Partial<HoldView> = {}): HoldView => ({
  phase: 'idle',
  interruptReason: null,
  text: '',
  stash: '',
  seconds: 0,
  outcome: null,
  canRetry: false,
  sendInterrupted: vi.fn(),
  retry: vi.fn(),
  discard: vi.fn(),
  dismiss: vi.fn(),
  ...overrides,
});

describe('MainBotHoldOverlay iOS keyboard inset lifecycle', () => {
  let vv: FakeVisualViewport;

  beforeEach(() => {
    vi.useFakeTimers();
    vv = new FakeVisualViewport();
    Object.defineProperty(window, 'visualViewport', { configurable: true, value: vv });
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      value: vi.fn((query: string) => ({
        matches: query === '(max-width: 767px)',
        media: query,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      })),
    });
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it('does not attach viewport listeners or scroll an unrelated focused composer when closed', () => {
    render(
      <I18nextProvider i18n={i18n}>
        <textarea data-testid="home-composer" />
        <MainBotHoldOverlay hold={makeHold({ phase: 'idle' })} bot={{ name: 'Vibey', avatar: null }} />
      </I18nextProvider>,
    );
    const homeComposer = screen.getByTestId('home-composer') as HTMLTextAreaElement;
    const scrollIntoView = vi.fn();
    homeComposer.scrollIntoView = scrollIntoView;

    homeComposer.focus();
    vv.height = 480;
    vv.dispatchEvent(new Event('resize'));
    vi.advanceTimersByTime(250);

    expect(vv.addSpy).not.toHaveBeenCalled();
    expect(scrollIntoView).not.toHaveBeenCalled();
  });

  it('applies iOS keyboard inset while editing and detaches listeners on close', async () => {
    const bot = { name: 'Vibey', avatar: null };
    const { rerender } = render(
      <I18nextProvider i18n={i18n}>
        <MainBotHoldOverlay hold={makeHold({ phase: 'editing', editText: 'hello' })} bot={bot} />
      </I18nextProvider>,
    );
    await act(async () => {
      await import('./MainBotHoldActiveOverlay');
      await Promise.resolve();
    });

    const editTextarea = screen.getByRole('textbox') as HTMLTextAreaElement;
    const scrollIntoView = vi.fn();
    editTextarea.scrollIntoView = scrollIntoView;
    const surface = editTextarea.closest('.fixed.inset-0.z-50') as HTMLDivElement;
    expect(surface).toBeTruthy();

    editTextarea.focus();
    vv.height = 420;
    vv.dispatchEvent(new Event('resize'));
    expect(surface.style.height).toBe('420px');

    vi.advanceTimersByTime(200);
    expect(scrollIntoView).toHaveBeenCalledWith({ block: 'end', behavior: 'smooth' });

    rerender(
      <I18nextProvider i18n={i18n}>
        <MainBotHoldOverlay hold={makeHold({ phase: 'idle' })} bot={bot} />
      </I18nextProvider>,
    );
    expect(vv.removeSpy).toHaveBeenCalledWith('resize', expect.any(Function), undefined);
    expect(vv.removeSpy).toHaveBeenCalledWith('scroll', expect.any(Function), undefined);
  });

  it('discards the active hold and resets the lazy overlay if the active overlay chunk throws', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    const resetSpy = vi.spyOn(LazyMainBotHoldActiveOverlay, 'reset');
    const discard = vi.fn();
    const bot = { name: 'Vibey', avatar: null };
    try {
      // Passing a broken editText/text getter forces an error inside MainBotHoldActiveOverlay render.
      const brokenHold = makeHold({ phase: 'editing', discard });
      Object.defineProperty(brokenHold, 'editText', {
        configurable: true,
        get() {
          throw new Error('simulated active overlay render failure');
        },
      });
      render(
        <I18nextProvider i18n={i18n}>
          <MainBotHoldOverlay hold={brokenHold} bot={bot} />
        </I18nextProvider>,
      );
      await act(async () => {
        await import('./MainBotHoldActiveOverlay');
        await Promise.resolve();
      });
      expect(resetSpy).toHaveBeenCalledTimes(1);
      expect(discard).toHaveBeenCalledTimes(1);
    } finally {
      resetSpy.mockRestore();
      consoleError.mockRestore();
    }
  });

  it('shows the starting card and 3-target arc while the microphone is still starting', async () => {
    render(
      <I18nextProvider i18n={i18n}>
        <MainBotHoldOverlay hold={makeHold({ phase: 'starting', micStarting: true })} bot={{ name: 'Vibey', avatar: null }} />
      </I18nextProvider>,
    );
    await act(async () => {
      await import('./MainBotHoldActiveOverlay');
      await Promise.resolve();
    });
    expect(screen.getByText('Starting the microphone…')).toBeTruthy();
    expect(document.querySelector('[data-voice-meter="starting"]')).toBeTruthy();
    expect(document.querySelector('[data-voice-target="lock"]')).toBeTruthy();
    expect(document.querySelector('[data-voice-target="cancel"]')).toBeTruthy();
  });
});
