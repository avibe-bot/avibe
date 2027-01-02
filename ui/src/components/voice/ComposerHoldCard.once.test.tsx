/** @vitest-environment jsdom */
// The words of a spoken message on its way stand once: on the card until the page draws them, then there.
import { createInstance } from 'i18next';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, expect, it, vi } from 'vitest';

import en from '@/i18n/en.json';
import { ComposerHoldCard, type ComposerHoldView } from './ComposerHold';

const i18n = createInstance();
void i18n.use(initReactI18next).init({ lng: 'en', resources: { en: { translation: en } }, interpolation: { escapeValue: false } });

const WORDS = 'Ship it on Thursday';
const hold = (state: Partial<ComposerHoldView>): ComposerHoldView => ({
  phase: 'settling',
  settleFor: 'send',
  interruptReason: null,
  text: WORDS,
  stash: '',
  seconds: 3,
  progress: 0,
  outcome: null,
  canRetry: false,
  sendInterrupted: vi.fn(),
  retry: vi.fn(),
  discard: vi.fn(),
  dismiss: vi.fn(),
  ...state,
} as ComposerHoldView);
const card = (state: Partial<ComposerHoldView>, drawsSent: boolean) => (
  <I18nextProvider i18n={i18n}>
    <ComposerHoldCard hold={hold(state)} pointer="touch" to={{ kind: 'session', label: 'Release' }} onEditFirst={vi.fn()} drawsSent={drawsSent} />
  </I18nextProvider>
);

afterEach(cleanup);

it('stays until the page draws the message, goes for as long as it is out, and comes back when it failed', async () => {
  const view = render(card({ sendOut: false }, false));
  await waitFor(() => expect(screen.getByText(WORDS)).toBeTruthy());
  // The page waits for something else first (files, a topic not made yet), or draws nothing at all.
  view.rerender(card({ sendOut: true }, false));
  expect(screen.getByText(WORDS)).toBeTruthy();
  view.rerender(card({ sendOut: true }, true));
  expect(screen.queryByText(WORDS)).toBeNull();
  // The server's own row took its place, before the answer.
  view.rerender(card({ sendOut: true }, false));
  expect(screen.queryByText(WORDS)).toBeNull();
  view.rerender(card({ phase: 'interrupted', interruptReason: 'send-failed', sendOut: false }, false));
  expect(screen.getByText(WORDS)).toBeTruthy();
  // The next one begins with its card again.
  view.rerender(card({ sendOut: true }, false));
  expect(screen.getByText(WORDS)).toBeTruthy();
});
