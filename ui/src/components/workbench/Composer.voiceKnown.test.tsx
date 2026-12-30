/* @vitest-environment jsdom */
import 'fake-indexeddb/auto';

import { createInstance } from 'i18next';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

vi.hoisted(() => {
  Range.prototype.getBoundingClientRect = () => new DOMRect();
  Range.prototype.getClientRects = () => [] as unknown as DOMRectList;
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  });
});
const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('../../lib/apiFetch', () => ({ apiFetch }));
vi.mock('../../lib/avibeFetch', async (importOriginal) => ({
  ...await importOriginal<typeof import('../../lib/avibeFetch')>(),
  primeCloudToken: vi.fn(),
}));

import { ToastProvider } from '../../context/ToastProvider';
import en from '../../i18n/en.json';
import { clearLocalSnapshots, setLocalSnapshotPrincipal } from '../../lib/localSnapshots';
import { beginVoiceStatusRead } from '../../lib/voiceAvailability';
import { answerVoiceConsent, closeVoiceConsent, noteVoiceStatus } from '../../lib/voiceConsent';
import * as lockdownMode from '../../lib/lockdownMode';
import * as voiceRuntimeLoader from '../../lib/voiceRuntimeLoader';
import { Composer } from './Composer';
import { DeferredMentionEditor } from './deferredMentionEditor';

// The composer's voice control renders from the last known transcription status
// for this reader, so it is in place from the first frame; the live read then
// decides, and once shown the control keeps its place (disabled) instead of
// leaving a gap.

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

const composer = () => (
  <I18nextProvider i18n={i18n}>
    <ToastProvider>
      <Composer sessionId="ses_a" onSend={() => undefined} onSearchAgents={async () => []} onSearchSessions={async () => []} />
    </ToastProvider>
  </I18nextProvider>
);

const voiceButton = () => screen.queryByRole('button', { name: en.chat.compose.voice }) as HTMLButtonElement | null;

// Every status read still out (the composer's own, and hold-to-talk's).
type Status = { available: boolean; max_file_bytes: number | null } | null;
let pending: Array<(status: Status) => void> = [];
const answer = (status: Status) => {
  const reads = pending;
  pending = [];
  for (const resolve of reads) resolve(status);
};

// The chat page loads its composer's editor before it mounts (routePages.ts).
beforeAll(async () => {
  await DeferredMentionEditor.preload();
});

beforeEach(() => {
  setLocalSnapshotPrincipal('local');
  pending = [];
  apiFetch.mockReset().mockImplementation((path: string) => {
    if (path !== '/api/asr/status') return new Promise(() => {});
    return new Promise((resolve) => {
      pending.push((status) => resolve(status ? { ok: true, json: async () => status } : { ok: false, json: async () => null }));
    });
  });
});

afterEach(async () => {
  cleanup();
  setLocalSnapshotPrincipal(null);
  await clearLocalSnapshots();
});

const know = (available: boolean) => beginVoiceStatusRead().remember({ available, maxFileBytes: null });

describe('Composer voice control from the last known status', () => {
  it('is in place at the first frame when voice was last known available', () => {
    know(true);
    render(composer());
    // No await: this is the first render, before the live status read answers.
    expect(voiceButton()).not.toBeNull();
    expect(voiceButton()!.disabled).toBe(false);
  });

  it('keeps its place, disabled, when the live read says voice is now unavailable', async () => {
    know(true);
    render(composer());
    const before = voiceButton();
    expect(before).not.toBeNull();

    await act(async () => answer({ available: false, max_file_bytes: null }));
    expect(voiceButton()).not.toBeNull();
    expect(voiceButton()!.disabled).toBe(true);
  });

  it('keeps the known state when the live read fails', async () => {
    know(true);
    render(composer());
    await act(async () => answer(null));
    expect(voiceButton()!.disabled).toBe(false);
  });

  it('stays absent when voice was last known unavailable and the live read agrees', async () => {
    know(false);
    render(composer());
    expect(voiceButton()).toBeNull();
    await act(async () => answer({ available: false, max_file_bytes: null }));
    expect(voiceButton()).toBeNull();
  });

  it('remembers the live answer for the next composer', async () => {
    render(composer());
    expect(voiceButton()).toBeNull();
    await act(async () => answer({ available: true, max_file_bytes: 1000 }));
    expect(voiceButton()).not.toBeNull();
    cleanup();

    render(composer());
    expect(voiceButton()).not.toBeNull();
  });

  it('shows a recoverable error toast when the deferred voice runtime chunk fails to load on start', async () => {
    know(true);
    noteVoiceStatus({ voice_consent: 'granted' });
    const loadSpy = vi.spyOn(voiceRuntimeLoader, 'loadVoiceRuntime')
      .mockRejectedValue(new TypeError('Failed to fetch dynamically imported module: voiceRuntime.js'));
    try {
      render(composer());
      const button = voiceButton();
      expect(button).not.toBeNull();

      await act(async () => {
        fireEvent.click(button!);
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(await screen.findByText(en.chat.compose.voiceStartFailed)).toBeTruthy();
      expect(button!.disabled).toBe(false);
    } finally {
      loadSpy.mockRestore();
      answerVoiceConsent('denied');
      closeVoiceConsent();
    }
  });

  it('shows voicePermissionFailed when macOS Desktop native capture rejects with permission', async () => {
    const win = window as Window & {
      __AVIBE_DESKTOP_SHELL__?: true;
      __AVIBE_DESKTOP_VOICE__?: 1;
      __TAURI_INTERNALS__?: { invoke?: ReturnType<typeof vi.fn> };
    };
    const invoke = vi.fn(async (cmd: string) => {
      if (cmd === 'desktop_voice_permission') return { state: 'undetermined' };
      if (cmd === 'desktop_voice_start') throw 'permission';
      return null;
    });
    win.__AVIBE_DESKTOP_SHELL__ = true;
    win.__AVIBE_DESKTOP_VOICE__ = 1;
    win.__TAURI_INTERNALS__ = { invoke };
    know(true);
    noteVoiceStatus({ voice_consent: 'granted' });
    try {
      render(composer());
      const button = voiceButton();
      expect(button).not.toBeNull();

      await act(async () => {
        fireEvent.click(button!);
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(await screen.findByText(en.chat.compose.voicePermissionFailed)).toBeTruthy();
      expect(screen.queryByText(en.chat.compose.voiceStartFailed)).toBeNull();
    } finally {
      delete win.__AVIBE_DESKTOP_SHELL__;
      delete win.__AVIBE_DESKTOP_VOICE__;
      delete win.__TAURI_INTERNALS__;
      answerVoiceConsent('denied');
      closeVoiceConsent();
    }
  });

  it('shows the Lockdown sentence in a browser when mediaDevices is absent under Lockdown Mode', async () => {
    const lockdownSpy = vi.spyOn(lockdownMode, 'isLockdownMode').mockReturnValue(true);
    const mediaDesc = Object.getOwnPropertyDescriptor(navigator, 'mediaDevices');
    Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: undefined });
    know(true);
    noteVoiceStatus({ voice_consent: 'granted' });
    try {
      render(composer());
      const button = voiceButton();
      expect(button).not.toBeNull();

      await act(async () => {
        fireEvent.click(button!);
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(await screen.findByText(en.voice.lockdownBlocked)).toBeTruthy();
      expect(screen.queryByText(en.chat.compose.voicePermissionFailed)).toBeNull();
      expect(screen.queryByText(en.chat.compose.voiceStartFailed)).toBeNull();
    } finally {
      lockdownSpy.mockRestore();
      if (mediaDesc) Object.defineProperty(navigator, 'mediaDevices', mediaDesc);
      else Reflect.deleteProperty(navigator, 'mediaDevices');
      answerVoiceConsent('denied');
      closeVoiceConsent();
    }
  });

  it('does not show the Lockdown sentence in macOS Desktop native voice capture even when Lockdown Mode is on', async () => {
    const lockdownSpy = vi.spyOn(lockdownMode, 'isLockdownMode').mockReturnValue(true);
    const win = window as Window & {
      __AVIBE_DESKTOP_SHELL__?: true;
      __AVIBE_DESKTOP_VOICE__?: 1;
      __TAURI_INTERNALS__?: { invoke?: ReturnType<typeof vi.fn> };
    };
    const invoke = vi.fn(async (cmd: string) => {
      if (cmd === 'desktop_voice_permission') return { state: 'undetermined' };
      if (cmd === 'desktop_voice_start') throw 'permission';
      return null;
    });
    win.__AVIBE_DESKTOP_SHELL__ = true;
    win.__AVIBE_DESKTOP_VOICE__ = 1;
    win.__TAURI_INTERNALS__ = { invoke };
    know(true);
    noteVoiceStatus({ voice_consent: 'granted' });
    try {
      render(composer());
      const button = voiceButton();
      expect(button).not.toBeNull();

      await act(async () => {
        fireEvent.click(button!);
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(await screen.findByText(en.chat.compose.voicePermissionFailed)).toBeTruthy();
      expect(screen.queryByText(en.voice.lockdownBlocked)).toBeNull();
    } finally {
      lockdownSpy.mockRestore();
      delete win.__AVIBE_DESKTOP_SHELL__;
      delete win.__AVIBE_DESKTOP_VOICE__;
      delete win.__TAURI_INTERNALS__;
      answerVoiceConsent('denied');
      closeVoiceConsent();
    }
  });
});
