/* @vitest-environment jsdom */
import { createInstance } from 'i18next';
import { cleanup, render, screen } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const lockdown = vi.hoisted(() => ({ active: false }));
const shellState = vi.hoisted(() => ({ nativeShell: false, desktopShell: false }));

vi.mock('@/lib/lockdownMode', () => ({
  isLockdownMode: () => lockdown.active,
}));
vi.mock('@/lib/native', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/native')>(),
  isNativeShell: () => shellState.nativeShell,
  hasNativeVoiceCapture: () => false,
}));
vi.mock('@/lib/desktopShell', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/desktopShell')>(),
  isDesktopShell: () => shellState.desktopShell,
  hasDesktopNativeVoiceCapture: () => false,
}));

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { ComposerHoldCard, type ComposerHoldView } from './ComposerHold';
import { MainBotVoiceToast, type HoldView } from './MainBotVoice';

const makeI18n = (lng: 'en' | 'zh') => {
  const instance = createInstance();
  void instance.use(initReactI18next).init({
    lng,
    fallbackLng: 'en',
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  return instance;
};

const failedHold = (): ComposerHoldView & HoldView => ({
  phase: 'idle',
  interruptReason: null,
  text: '',
  stash: '',
  seconds: 0,
  progress: 0,
  outcome: 'mic-failed',
  canRetry: false,
  sendInterrupted: vi.fn(),
  retry: vi.fn(),
  discard: vi.fn(),
  dismiss: vi.fn(),
});

const sessionTarget = { kind: 'session' as const, label: 'Test' };

beforeEach(() => {
  lockdown.active = false;
  shellState.nativeShell = false;
  shellState.desktopShell = false;
});

afterEach(() => {
  cleanup();
});

describe('Lockdown Mode voice copy in ComposerHoldCard and MainBotVoiceToast', () => {
  it.each([
    ['en', en.voice.lockdownBlocked, en.voice.micFailed],
    ['zh', zh.voice.lockdownBlocked, zh.voice.micFailed],
  ] as const)('shows the Lockdown sentence in %s for mic-failed in a browser', (lng, expected, ordinary) => {
    lockdown.active = true;
    const i18n = makeI18n(lng);

    const { unmount } = render(
      <I18nextProvider i18n={i18n}>
        <ComposerHoldCard hold={failedHold()} pointer="touch" to={sessionTarget} onEditFirst={vi.fn()} />
      </I18nextProvider>,
    );
    expect(screen.getByText(expected)).toBeTruthy();
    expect(screen.queryByText(ordinary)).toBeNull();
    unmount();

    render(
      <I18nextProvider i18n={i18n}>
        <MainBotVoiceToast
          hold={failedHold()}
          bot={{ name: 'Vibey', avatar: null }}
          onView={vi.fn()}
        />
      </I18nextProvider>,
    );
    expect(screen.getByText(expected)).toBeTruthy();
    expect(screen.queryByText(ordinary)).toBeNull();
  });

  it('keeps voice.micFailed outside Lockdown Mode', () => {
    const i18n = makeI18n('en');

    const { unmount } = render(
      <I18nextProvider i18n={i18n}>
        <ComposerHoldCard hold={failedHold()} pointer="touch" to={sessionTarget} onEditFirst={vi.fn()} />
      </I18nextProvider>,
    );
    expect(screen.getByText(en.voice.micFailed)).toBeTruthy();
    expect(screen.queryByText(en.voice.lockdownBlocked)).toBeNull();
    unmount();

    render(
      <I18nextProvider i18n={i18n}>
        <MainBotVoiceToast
          hold={failedHold()}
          bot={{ name: 'Vibey', avatar: null }}
          onView={vi.fn()}
        />
      </I18nextProvider>,
    );
    expect(screen.getByText(en.voice.micFailed)).toBeTruthy();
    expect(screen.queryByText(en.voice.lockdownBlocked)).toBeNull();
  });

  it.each([
    ['an older iOS App shell without voiceCapture', { nativeShell: true, desktopShell: false }],
    ['an older Desktop App shell without native voice capture', { nativeShell: false, desktopShell: true }],
  ])('keeps voice.micFailed when Lockdown Mode is on inside %s', (_label, flags) => {
    lockdown.active = true;
    shellState.nativeShell = flags.nativeShell;
    shellState.desktopShell = flags.desktopShell;
    const i18n = makeI18n('en');

    const { unmount } = render(
      <I18nextProvider i18n={i18n}>
        <ComposerHoldCard hold={failedHold()} pointer="touch" to={sessionTarget} onEditFirst={vi.fn()} />
      </I18nextProvider>,
    );
    expect(screen.getByText(en.voice.micFailed)).toBeTruthy();
    expect(screen.queryByText(en.voice.lockdownBlocked)).toBeNull();
    unmount();

    render(
      <I18nextProvider i18n={i18n}>
        <MainBotVoiceToast
          hold={failedHold()}
          bot={{ name: 'Vibey', avatar: null }}
          onView={vi.fn()}
        />
      </I18nextProvider>,
    );
    expect(screen.getByText(en.voice.micFailed)).toBeTruthy();
    expect(screen.queryByText(en.voice.lockdownBlocked)).toBeNull();
  });
});
