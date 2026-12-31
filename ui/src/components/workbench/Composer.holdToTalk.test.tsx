/* @vitest-environment jsdom */

// Holding the empty composer to talk (ui/design: composer/hold-desktop/*, composer/hold-mobile/*).
// The gesture, the microphone, and the transcript are `useHoldToTalk`'s (its own tests cover
// them); these check what the composer decides: when a press may become a hold, which numbers a
// mouse and a finger get, what a spoken message is sent with, and what the composer shows.

import { createInstance } from 'i18next';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { HoldToTalkOptions } from '../voice/useHoldToTalk';

vi.hoisted(() => {
  Range.prototype.getBoundingClientRect = () => new DOMRect();
  Range.prototype.getClientRects = () => [] as unknown as DOMRectList;
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn().mockReturnValue({ matches: false }),
  });
});

const apiFetch = vi.hoisted(() => vi.fn());
const nativeHapticImpact = vi.hoisted(() => vi.fn());
const uploadWorkbenchAttachment = vi.hoisted(() => vi.fn());
vi.mock('../../lib/apiFetch', () => ({ apiFetch }));
vi.mock('../../lib/native', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/native')>()),
  nativeHapticImpact,
}));
vi.mock('../../lib/avibeFetch', async (importOriginal) => ({
  ...await importOriginal<typeof import('../../lib/avibeFetch')>(),
  primeCloudToken: vi.fn(),
}));
vi.mock('../../lib/workbenchUpload', async (importOriginal) => ({
  ...await importOriginal<typeof import('../../lib/workbenchUpload')>(),
  uploadWorkbenchAttachment,
}));

type Phase = 'idle' | 'pressing' | 'starting' | 'listening' | 'recording' | 'armed' | 'locked' | 'settling' | 'interrupted';
const hookMock = vi.hoisted(() => ({
  options: null as HoldToTalkOptions | null,
  state: {} as Record<string, unknown>,
  bind: {
    onPointerDown: vi.fn(),
    onPointerMove: vi.fn(),
    onPointerUp: vi.fn(),
    onPointerCancel: vi.fn(),
    onLostPointerCapture: vi.fn(),
    onContextMenu: vi.fn((event: { preventDefault: () => void }) => event.preventDefault()),
    onClick: vi.fn(),
  },
  discard: vi.fn(),
  sendInterrupted: vi.fn(),
  sendLocked: vi.fn(),
  cancelLocked: vi.fn(),
  undoCancel: vi.fn(),
  startLocked: vi.fn(),
  retry: vi.fn(),
  dismiss: vi.fn(),
}));
vi.mock('../voice/useHoldToTalk', async (importOriginal) => ({
  ...await importOriginal<typeof import('../voice/useHoldToTalk')>(),
  useHoldToTalk: (options: HoldToTalkOptions) => {
    hookMock.options = options;
    return {
      phase: 'idle' as Phase,
      over: 'home',
      retarget: vi.fn(),
      settleFor: null,
      interruptReason: null,
      text: '',
      stash: '',
      editText: '',
      setEditText: vi.fn(),
      seconds: 0,
      progress: 0,
      outcome: null,
      canUndoCancel: false,
      geo: null,
      pointer: 'mouse',
      available: true,
      holdable: true,
      canRetry: false,
      micStarting: false,
      bind: { ...hookMock.bind, style: undefined },
      sendInterrupted: hookMock.sendInterrupted,
      sendLocked: hookMock.sendLocked,
      cancelLocked: hookMock.cancelLocked,
      undoCancel: hookMock.undoCancel,
      startLocked: hookMock.startLocked,
      retry: hookMock.retry,
      discard: hookMock.discard,
      dismiss: hookMock.dismiss,
      ...hookMock.state,
    };
  },
}));

import { ToastProvider } from '../../context/ToastProvider';
import en from '../../i18n/en.json';
import { sessionDraftAttachmentsCache } from '../../lib/sessionDraftAttachmentsCache';
import { VOICE_MESSAGE_METADATA } from '../../lib/voiceMessage';
import { Composer, type ComposerAttachment } from './Composer';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

type Props = Partial<React.ComponentProps<typeof Composer>>;

const view = (props: Props = {}) => (
  <I18nextProvider i18n={i18n}>
    <ToastProvider>
      <Composer sessionId="ses_hold" layout="stacked" onSend={() => undefined} {...props} />
    </ToastProvider>
  </I18nextProvider>
);

const renderComposer = (props: Props = {}) => render(view(props));
const box = () => document.querySelector<HTMLElement>('[data-hold-to-talk], .composer-edge')!;
const textarea = () => screen.getByRole('textbox') as HTMLTextAreaElement;

const asrAvailable = async () => {
  // The composer reads speech availability once; until it answers, nothing may be held.
  await waitFor(() => expect(apiFetch).toHaveBeenCalledWith('/api/asr/status'));
  await waitFor(() => expect(box().getAttribute('data-hold-to-talk')).toBe('ready'));
};

beforeEach(() => {
  hookMock.options = null;
  hookMock.state = {};
  for (const fn of [...Object.values(hookMock.bind), hookMock.discard, hookMock.sendInterrupted, hookMock.sendLocked, hookMock.cancelLocked, hookMock.undoCancel, hookMock.startLocked, hookMock.retry, hookMock.dismiss]) fn.mockClear();
  apiFetch.mockReset().mockImplementation(async (path: string) => {
    if (path === '/api/asr/status') return new Response(JSON.stringify({ available: true }), { status: 200 });
    return new Response('{}', { status: 200 });
  });
  nativeHapticImpact.mockReset().mockResolvedValue(true);
  uploadWorkbenchAttachment.mockReset().mockResolvedValue({
    token: 'media-token',
    name: 'attachment',
    mime: 'application/octet-stream',
    size: 3,
    kind: 'file',
    url: '/api/media/media-token',
  });
  sessionDraftAttachmentsCache.clear('ses_hold');
});

afterEach(() => {
  vi.restoreAllMocks();
  delete (window as { __AVIBE_DESKTOP_SHELL__?: true }).__AVIBE_DESKTOP_SHELL__;
  cleanup();
});

describe('when a press may become a hold', () => {
  it('lets a mouse hold an empty composer, focused or not, and says so in the placeholder', async () => {
    renderComposer();
    await asrAvailable();
    expect(textarea().placeholder).toBe(en.voice.composer.placeholder);
    expect(hookMock.options!.canHold!('mouse')).toBe(true);
    textarea().focus();
    expect(hookMock.options!.canHold!('mouse')).toBe(true);
  });

  it('lets a finger hold only while the keyboard is down', async () => {
    renderComposer();
    await asrAvailable();
    expect(hookMock.options!.canHold!('touch')).toBe(true);
    act(() => textarea().focus());
    expect(hookMock.options!.canHold!('touch')).toBe(false);
    expect(hookMock.options!.canHold!('pen')).toBe(false);
  });

  it('gives the press back to the system once there is text', async () => {
    renderComposer();
    await asrAvailable();
    fireEvent.change(textarea(), { target: { value: 'hello' } });
    expect(hookMock.options!.canHold!('mouse')).toBe(false);
    expect(hookMock.options!.canHold!('touch')).toBe(false);
    expect(textarea().placeholder).toBe(en.chat.compose.placeholder);
    expect(box().getAttribute('data-hold-to-talk')).toBeNull();
  });

  it('holds nothing without speech recognition, and shows no hint', async () => {
    apiFetch.mockImplementation(async () => new Response(JSON.stringify({ available: false }), { status: 200 }));
    renderComposer();
    await waitFor(() => expect(apiFetch).toHaveBeenCalledWith('/api/asr/status'));
    expect(hookMock.options!.canHold!('mouse')).toBe(false);
    expect(textarea().placeholder).toBe(en.chat.compose.placeholder);
  });

  it('holds nothing while the composer is disabled', async () => {
    renderComposer({ disabled: true });
    await waitFor(() => expect(apiFetch).toHaveBeenCalledWith('/api/asr/status'));
    expect(hookMock.options!.canHold!('mouse')).toBe(false);
  });

  it('uses the caller’s hold placeholder where it overrides the idle one', async () => {
    renderComposer({ placeholder: 'Tell the agent what you want…', holdPlaceholder: 'Tell the agent, or hold to talk' });
    await asrAvailable();
    expect(textarea().placeholder).toBe('Tell the agent, or hold to talk');
  });

  it('keeps the busy placeholder while a turn runs', async () => {
    renderComposer({ busy: true, busyPlaceholder: 'Chief Security Officer is working…' });
    await asrAvailable();
    expect(textarea().placeholder).toBe('Chief Security Officer is working…');
  });
});

describe('the gesture', () => {
  it('gives a mouse the longer hold with a ring and leave-to-cancel, and a finger the defaults', async () => {
    renderComposer();
    await asrAvailable();
    const gesture = hookMock.options!.gesture as (pointerType: string) => object;
    expect(gesture('mouse')).toEqual({ holdMs: 350, ringDelayMs: 100, slopPx: 6, cancel: 'leave', cancelPx: 16, uncancelPx: 0 });
    expect(gesture('touch')).toEqual({});
    expect(hookMock.options!.onSystemInterrupt).toBe('interrupt');
  });

  it("hears a take in the composer's own conversation", async () => {
    const context = { reply: 'Ship it Thursday.', userPrevious: 'When do we ship?' };
    renderComposer({ readVoiceContext: () => context });
    await asrAvailable();
    expect(hookMock.options!.context!()).toBe(context);
  });

  it('measures leave-to-cancel against the whole box and anchors the desktop arc to the press X', async () => {
    renderComposer();
    await asrAvailable();
    const rect = new DOMRect(10, 20, 300, 90);
    box().getBoundingClientRect = () => rect;
    expect(hookMock.options!.bounds!()).toBe(rect);
    expect(hookMock.options!.arcFollowsPressX).toBe(true);
  });

  it('never takes a press on one of the box’s controls', async () => {
    renderComposer();
    await asrAvailable();
    fireEvent.pointerDown(screen.getByRole('button', { name: en.chat.compose.attach }), { button: 0, pointerType: 'mouse' });
    expect(hookMock.bind.onPointerDown).not.toHaveBeenCalled();
    fireEvent.pointerDown(textarea(), { button: 0, pointerType: 'mouse' });
    expect(hookMock.bind.onPointerDown).toHaveBeenCalledTimes(1);
  });

  it('leaves the right-click menu alone at rest', async () => {
    renderComposer();
    await asrAvailable();
    const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true });
    textarea().dispatchEvent(event);
    expect(event.defaultPrevented).toBe(false);
    expect(hookMock.bind.onContextMenu).not.toHaveBeenCalled();
  });

  it('keeps the system menu away during a live press', async () => {
    hookMock.state = { phase: 'recording' };
    renderComposer();
    await waitFor(() => expect(apiFetch).toHaveBeenCalledWith('/api/asr/status'));
    const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true });
    textarea().dispatchEvent(event);
    expect(event.defaultPrevented).toBe(true);
  });

  it('focuses the input on a tap', async () => {
    renderComposer();
    await asrAvailable();
    act(() => hookMock.options!.onTap!());
    expect(document.activeElement).toBe(textarea());
  });
});

describe('sending what was said', () => {
  it('sends the text marked as spoken, with the staged files, and clears them', async () => {
    const onSend = vi.fn<(text: string, attachments?: ComposerAttachment[], references?: unknown, metadata?: Record<string, unknown>) => boolean>(() => true);
    const { container } = renderComposer({ onSend, stageMedia: true, sessionId: undefined });
    await asrAvailable();
    const input = container.querySelector<HTMLInputElement>('input[type="file"]')!;
    const file = new File(['png'], 'scan.png', { type: 'image/png' });
    globalThis.URL.createObjectURL = vi.fn(() => 'blob:scan');
    globalThis.URL.revokeObjectURL = vi.fn();
    fireEvent.change(input, { target: { files: [file] } });
    await screen.findByText('scan.png');
    let accepted = false;
    await act(async () => {
      accepted = await hookMock.options!.send('Fix the token refresh first.', VOICE_MESSAGE_METADATA);
    });
    expect(accepted).toBe(true);
    expect(onSend).toHaveBeenCalledTimes(1);
    const [text, attachments, references, metadata] = onSend.mock.calls[0];
    expect(text).toBe('Fix the token refresh first.');
    expect(attachments?.map((attachment) => attachment.name)).toEqual(['scan.png']);
    expect(references).toBeUndefined();
    expect(metadata).toEqual({ input: 'voice' });
    await waitFor(() => expect(screen.queryByText('scan.png')).toBeNull());
    expect(nativeHapticImpact).not.toHaveBeenCalled();
  });

  it('reports a refused send to the hook, which keeps the words', async () => {
    renderComposer({ onSend: () => false });
    await asrAvailable();
    let accepted = true;
    await act(async () => {
      accepted = await hookMock.options!.send('Hello', VOICE_MESSAGE_METADATA);
    });
    expect(accepted).toBe(false);
  });

  it('reports a send that threw as refused', async () => {
    renderComposer({ onSend: () => { throw new Error('offline'); } });
    await asrAvailable();
    await expect(hookMock.options!.send('Hello', VOICE_MESSAGE_METADATA)).resolves.toBe(false);
  });

  it('keeps a newer attachment after an earlier hold send succeeds', async () => {
    const oldAttachment = {
      token: 'old-token',
      name: 'old.txt',
      mime: 'text/plain',
      size: 3,
      kind: 'file' as const,
      url: '/api/media/old-token',
    };
    sessionDraftAttachmentsCache.write('ses_hold', [oldAttachment]);
    let release!: (value: boolean) => void;
    const firstSend = vi.fn(() => new Promise<boolean>((resolve) => {
      release = resolve;
    }));
    const first = renderComposer({ onSend: firstSend });
    await asrAvailable();

    let sendPromise!: Promise<boolean>;
    act(() => {
      sendPromise = hookMock.options!.send('spoken', VOICE_MESSAGE_METADATA);
    });
    await waitFor(() => expect(firstSend).toHaveBeenCalledTimes(1));
    first.unmount();

    uploadWorkbenchAttachment.mockResolvedValue({
      token: 'new-token',
      name: 'new.txt',
      mime: 'text/plain',
      size: 3,
      kind: 'file',
      url: '/api/media/new-token',
    });
    const second = renderComposer({ onSend: vi.fn() });
    await asrAvailable();
    fireEvent.change(
      second.container.querySelector<HTMLInputElement>('input[type="file"]')!,
      { target: { files: [new File(['new'], 'new.txt', { type: 'text/plain' })] } },
    );
    await screen.findByText('new.txt');

    await act(async () => {
      release(true);
      await sendPromise;
    });
    expect(sessionDraftAttachmentsCache.read('ses_hold').map(({ token }) => token)).toEqual(['new-token']);
    expect(screen.getByText('new.txt')).toBeTruthy();
  });
});

describe('typed send haptics', () => {
  it('fires after a typed send is accepted', async () => {
    const onSend = vi.fn(() => true);
    renderComposer({ onSend });
    fireEvent.change(textarea(), { target: { value: 'Ship it' } });

    fireEvent.click(screen.getByRole('button', { name: en.chat.compose.send }));
    await waitFor(() => expect(onSend).toHaveBeenCalledWith('Ship it', [], undefined, undefined));
    expect(nativeHapticImpact).toHaveBeenCalledWith('light');
  });

  it('does not fire when the send is refused', async () => {
    renderComposer({ onSend: () => false });
    fireEvent.change(textarea(), { target: { value: 'Try again' } });

    fireEvent.click(screen.getByRole('button', { name: en.chat.compose.send }));
    await waitFor(() => expect(textarea().value).toBe('Try again'));
    expect(nativeHapticImpact).not.toHaveBeenCalled();
  });
});

describe('what the composer shows', () => {
  it('shows the take above the arc, the three targets, and the box as a live recorder bar', async () => {
    hookMock.state = { phase: 'recording', over: 'home', text: 'Fix the token refresh, ', stash: 'then run the regression', seconds: 6 };
    renderComposer({ voiceTarget: { name: 'Chief Security Officer', avatar: null } });
    expect(await screen.findByText('To Chief Security Officer')).toBeTruthy();
    expect(screen.getByText('Fix the token refresh,')).toBeTruthy();
    expect(screen.getByText(en.voice.lock)).toBeTruthy();
    expect(screen.getByText(en.voice.cancel)).toBeTruthy();
    expect(screen.getByText(en.voice.edit)).toBeTruthy();
    expect(screen.getByText(en.voice.hintHomeMouse)).toBeTruthy();
  });

  it('puts an interrupted take in the draft to edit via the Edit arc button, and lets the take go', async () => {
    const onDraftChange = vi.fn();
    hookMock.state = { phase: 'interrupted', interruptReason: 'dropped', text: 'Fix the token refresh first' };
    renderComposer({ onDraftChange, voiceTarget: { name: 'Fix the cache', title: 'To “Fix the cache”' } });
    await waitFor(() => expect(apiFetch).toHaveBeenCalledWith('/api/asr/status'));
    fireEvent.click(screen.getByRole('button', { name: en.voice.edit }));
    expect(textarea().value).toBe('Fix the token refresh first');
    expect(onDraftChange).toHaveBeenLastCalledWith('Fix the token refresh first');
    expect(hookMock.discard).toHaveBeenCalledTimes(1);
  });

  it('offers retry only when the recording can be transcribed again, and sends from the composer bar', async () => {
    hookMock.state = { phase: 'interrupted', interruptReason: 'failed', text: 'Hello', canRetry: false };
    const { rerender } = renderComposer();
    expect(screen.queryByRole('button', { name: en.voice.retry })).toBeNull();
    hookMock.state = { ...hookMock.state, canRetry: true };
    rerender(view());
    fireEvent.click(screen.getByRole('button', { name: en.voice.retry }));
    expect(hookMock.retry).toHaveBeenCalledTimes(1);
    // It lies over the box's own controls, and like them a finger resting on it selects nothing.
    expect(screen.getByRole('button', { name: en.voice.send }).closest('.select-none')).not.toBeNull();
    fireEvent.click(screen.getByRole('button', { name: en.voice.send }));
    expect(hookMock.sendLocked).toHaveBeenCalledTimes(1);
  });

  it('shows locked tap buttons (Send in the Lock slot + bar Send), Tap-to-send hint, and undo toast after cancelling', async () => {
    hookMock.state = { phase: 'locked', text: 'Keep talking hands-free', seconds: 8 };
    const { container, rerender } = renderComposer();
    expect(screen.getByText(en.voice.hintLocked)).toBeTruthy();
    expect(en.voice.hintLocked).toBe('Tap to send');

    // Lock slot becomes the primary Send button with the "Send" label (no duplicate clock) and VoiceOver "Send" label.
    const arcSend = container.querySelector<HTMLButtonElement>('[data-voice-target="send"]');
    expect(arcSend).not.toBeNull();
    expect(arcSend!.getAttribute('aria-label')).toBe(en.voice.send);
    expect(arcSend!.textContent).toBe(en.voice.send);
    expect(arcSend!.textContent).not.toContain('0:08');
    fireEvent.click(arcSend!);
    expect(hookMock.sendLocked).toHaveBeenCalledTimes(1);

    // Existing composer-bar Send button keeps working too.
    const sendButtons = screen.getAllByRole('button', { name: en.voice.send });
    expect(sendButtons).toHaveLength(2);
    const barSend = sendButtons.find((btn) => btn !== arcSend)!;
    fireEvent.click(barSend);
    expect(hookMock.sendLocked).toHaveBeenCalledTimes(2);

    fireEvent.click(screen.getByRole('button', { name: en.voice.cancel }));
    expect(hookMock.cancelLocked).toHaveBeenCalledTimes(1);

    // Near 5-minute cap keeps the Send button with warning state and near-cap hint.
    hookMock.state = { phase: 'locked', text: 'Almost at five minutes', seconds: 280 };
    rerender(view());
    expect(screen.getByText(en.voice.hintLockedNearCap)).toBeTruthy();
    expect(container.querySelector('[data-voice-target="send"]')?.getAttribute('data-voice-warn')).toBe('true');

    hookMock.state = { phase: 'idle', outcome: 'cancelled', canUndoCancel: true };
    rerender(view());
    expect(screen.getByText(en.voice.cancelledShort)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: en.voice.undo }));
    expect(hookMock.undoCancel).toHaveBeenCalledTimes(1);
  });

  it('keeps Edit enabled while locked even when no live preview text has arrived yet', () => {
    const editLocked = vi.fn();
    hookMock.state = { phase: 'locked', text: '', stash: '', seconds: 5, editLocked };
    renderComposer();
    const editBtn = screen.getByRole('button', { name: en.voice.edit }) as HTMLButtonElement;
    expect(editBtn.disabled).toBe(false);
    fireEvent.click(editBtn);
    expect(editLocked).toHaveBeenCalledTimes(1);
  });

  it('exposes a VoiceOver hands-free action that starts directly in locked mode', async () => {
    renderComposer();
    await asrAvailable();
    fireEvent.click(screen.getByRole('button', { name: en.voice.recordHandsFree }));
    expect(hookMock.startLocked).toHaveBeenCalledTimes(1);
  });

  it('lands tidied text from onEdit into the draft', async () => {
    const onDraftChange = vi.fn();
    renderComposer({ onDraftChange });
    await asrAvailable();
    act(() => hookMock.options?.onEdit?.('Tidied message ready to edit'));
    expect(textarea().value).toBe('Tidied message ready to edit');
    expect(onDraftChange).toHaveBeenLastCalledWith('Tidied message ready to edit');
  });

  it('turns the mic button off during a hold, so a tap dictation cannot start over it', async () => {
    hookMock.state = { phase: 'listening' };
    renderComposer();
    await waitFor(() => expect(screen.getByRole('button', { name: en.chat.compose.voice })).toHaveProperty('disabled', true));
  });

  it('shows the starting words, starting meter, and slide arc on the composer while starting', async () => {
    hookMock.state = { phase: 'starting', micStarting: true };
    renderComposer();
    expect(await screen.findByText('Starting the microphone…')).toBeTruthy();
    expect(document.querySelector('[data-voice-meter="starting"]')).toBeTruthy();
    expect(document.querySelector('[data-voice-target="lock"]')).toBeTruthy();
    expect(document.querySelector('[data-voice-target="cancel"]')).toBeTruthy();
  });

  it.each([
    ['no-device', en.voice.noDevice],
    ['mic-failed', en.voice.micFailed],
  ])('shows an actionable %s note', async (outcome, note) => {
    hookMock.state = { outcome };
    renderComposer();
    expect(await screen.findByText(note)).toBeTruthy();
  });

  it.each([
    ['MacIntel', en.voice.deniedDesktop],
    ['Win32', en.voice.deniedDesktopOther],
  ])('points a refused Desktop microphone on %s to the appropriate system settings', async (platform, note) => {
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    vi.spyOn(navigator, 'platform', 'get').mockReturnValue(platform);
    hookMock.state = { outcome: 'denied' };
    renderComposer();
    expect(await screen.findByText(note)).toBeTruthy();
    expect(screen.queryByText(en.voice.composer.deniedBrowser)).toBeNull();
  });

  it('says what a press that sent nothing led to', async () => {
    hookMock.state = { outcome: 'denied' };
    renderComposer();
    expect(await screen.findByText(en.voice.deniedTitle)).toBeTruthy();
    expect(screen.getByText(en.voice.composer.deniedBrowser)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: en.voice.dismiss }));
    expect(hookMock.dismiss).toHaveBeenCalled();
  });
});

describe('one send at a time', () => {
  it('keeps Send and Enter off while a take owns the box, so staged files go with one message', async () => {
    hookMock.state = { phase: 'settling', text: 'Look at this' };
    const onSend = vi.fn(() => true);
    const { container } = renderComposer({ onSend });
    await waitFor(() => expect(apiFetch).toHaveBeenCalledWith('/api/asr/status'));
    globalThis.URL.createObjectURL = vi.fn(() => 'blob:scan');
    globalThis.URL.revokeObjectURL = vi.fn();
    fireEvent.change(container.querySelector<HTMLInputElement>('input[type="file"]')!, {
      target: { files: [new File(['png'], 'scan.png', { type: 'image/png' })] },
    });
    await screen.findByText('scan.png');
    expect(screen.getByRole('button', { name: en.chat.compose.send })).toHaveProperty('disabled', true);
    fireEvent.keyDown(textarea(), { key: 'Enter' });
    expect(onSend).not.toHaveBeenCalled();
  });

  it('refuses a spoken send while another send carrying staged files is on its way', async () => {
    let release!: (value: boolean) => void;
    const onSend = vi.fn(() => new Promise<boolean>((resolve) => { release = resolve; }));
    const { container } = renderComposer({ onSend, stageMedia: true, sessionId: undefined });
    await asrAvailable();
    globalThis.URL.createObjectURL = vi.fn(() => 'blob:staged');
    globalThis.URL.revokeObjectURL = vi.fn();
    fireEvent.change(container.querySelector<HTMLInputElement>('input[type="file"]')!, {
      target: { files: [new File(['png'], 'staged.png', { type: 'image/png' })] },
    });
    await screen.findByText('staged.png');
    let first!: Promise<boolean>;
    act(() => {
      first = hookMock.options!.send('First', VOICE_MESSAGE_METADATA);
    });
    expect(hookMock.options!.canHold?.('touch')).toBe(false);
    await expect(hookMock.options!.send('Second', VOICE_MESSAGE_METADATA)).resolves.toBe(false);
    await act(async () => {
      release(true);
      await first;
    });
    expect(onSend).toHaveBeenCalledTimes(1);
  });

  it('allows a follow-up plain voice hold while blocking typed submits and snapshotting attachments via prepareSend', async () => {
    let releaseFirst!: (value: boolean) => void;
    let releaseSecond!: (value: boolean) => void;
    const onSend = vi.fn()
      .mockImplementationOnce(() => new Promise<boolean>((resolve) => { releaseFirst = resolve; }))
      .mockImplementationOnce(() => new Promise<boolean>((resolve) => { releaseSecond = resolve; }));
    const { container } = renderComposer({ onSend, stageMedia: true, sessionId: undefined });
    await asrAvailable();
    globalThis.URL.createObjectURL = vi.fn(() => 'blob:later');
    globalThis.URL.revokeObjectURL = vi.fn();

    let first!: Promise<boolean>;
    act(() => {
      first = hookMock.options!.send('First', VOICE_MESSAGE_METADATA);
    });
    expect(hookMock.options!.canHold?.('touch')).toBe(true);

    // Typed Enter/Send must wait while voice sends are in flight so typed input never jumps ahead.
    fireEvent.change(textarea(), { target: { value: 'Typed three' } });
    expect(screen.getByRole('button', { name: en.chat.compose.send })).toHaveProperty('disabled', true);
    fireEvent.keyDown(textarea(), { key: 'Enter' });
    expect(onSend).toHaveBeenCalledTimes(1);

    // Take 2 snapshots its empty attachments at prepareSend time; a file staged afterward must NOT
    // leave with take 2.
    const preparedSecond = hookMock.options!.prepareSend!();
    const sendSecond = typeof preparedSecond === 'function' ? preparedSecond : preparedSecond.send;
    fireEvent.change(container.querySelector<HTMLInputElement>('input[type="file"]')!, {
      target: { files: [new File(['png'], 'later.png', { type: 'image/png' })] },
    });
    await screen.findByText('later.png');

    let second!: Promise<boolean>;
    act(() => {
      second = sendSecond('Second', VOICE_MESSAGE_METADATA);
    });
    expect(onSend).toHaveBeenCalledTimes(2);
    expect(onSend.mock.calls[1][1]).toEqual([]);

    await act(async () => {
      releaseFirst(true);
      await expect(first).resolves.toBe(true);
      releaseSecond(true);
      await expect(second).resolves.toBe(true);
    });
    // later.png stays staged for the next send and typed Submit re-enables once voice sends settle.
    expect(screen.getByText('later.png')).toBeTruthy();
    expect(screen.getByRole('button', { name: en.chat.compose.send })).toHaveProperty('disabled', false);
  });

  it('calls the newest onSend prop when a queued voice send dispatches after pending-topic adoption', async () => {
    const staleSend = vi.fn(async () => false);
    const adoptedSend = vi.fn(async () => true);
    const { rerender } = renderComposer({ onSend: staleSend, stageMedia: true, sessionId: undefined });
    await asrAvailable();

    const prepared = hookMock.options!.prepareSend!();
    const sendQueued = typeof prepared === 'function' ? prepared : prepared.send;
    rerender(view({ onSend: adoptedSend, stageMedia: false, sessionId: 'ses_adopted' }));

    await act(async () => {
      await expect(sendQueued('Second take', VOICE_MESSAGE_METADATA)).resolves.toBe(true);
    });
    expect(staleSend).not.toHaveBeenCalled();
    expect(adoptedSend).toHaveBeenCalledExactlyOnceWith('Second take', [], undefined, VOICE_MESSAGE_METADATA);
  });
});

describe('the system’s touch gestures', () => {
  const touchStart = (target: Element) => {
    const event = new Event('touchstart', { bubbles: true, cancelable: true });
    target.dispatchEvent(event);
    return event;
  };

  it('keeps a touch the hold took away from the system, even once the hold has started', async () => {
    const { rerender } = renderComposer();
    await asrAvailable();
    fireEvent.pointerDown(textarea(), { button: 0, pointerType: 'touch' });
    // The hold's own state lands before the touch's touchstart.
    hookMock.state = { phase: 'pressing' };
    rerender(view());
    expect(touchStart(textarea()).defaultPrevented).toBe(true);
    // And the touch styles stay on through the press (jsdom keeps only the standard one).
    expect(box().style.touchAction).toBe('none');
  });

  it('lights the box for a finger only once the press outlasts the ring delay, so a tap does not flash', async () => {
    const { rerender } = renderComposer();
    await asrAvailable();
    fireEvent.pointerDown(textarea(), { button: 0, pointerType: 'touch' });
    hookMock.state = { phase: 'pressing', progress: 0 };
    rerender(view());
    expect(document.querySelector('.bg-mint\\/10')).toBeNull();
    hookMock.state = { phase: 'pressing', progress: 0.3 };
    rerender(view());
    expect(document.querySelector('.bg-mint\\/10')).not.toBeNull();
  });

  it('suppresses touchstart on a follow-up hold started while an earlier voice send settles in the background', async () => {
    const { rerender } = renderComposer();
    await asrAvailable();
    hookMock.state = { phase: 'settling', settleFor: 'send', acceptsPress: true };
    rerender(view());
    fireEvent.pointerDown(textarea(), { button: 0, pointerType: 'touch' });
    expect(touchStart(textarea()).defaultPrevented).toBe(true);
    expect(box().style.touchAction).toBe('none');
  });

  it('leaves a touch the hold refused to the system', async () => {
    renderComposer();
    await asrAvailable();
    act(() => textarea().focus());
    fireEvent.pointerDown(textarea(), { button: 0, pointerType: 'touch' });
    expect(touchStart(textarea()).defaultPrevented).toBe(false);
    fireEvent.pointerDown(screen.getByRole('button', { name: en.chat.compose.attach }), { button: 0, pointerType: 'touch' });
    expect(touchStart(screen.getByRole('button', { name: en.chat.compose.attach })).defaultPrevented).toBe(false);
  });
});

describe('a refused spoken send', () => {
  it('stays with the take while the composer is here', async () => {
    const onDraftChange = vi.fn();
    renderComposer({ onSend: () => false, onDraftChange });
    await asrAvailable();
    await expect(hookMock.options!.send('Keep these words', VOICE_MESSAGE_METADATA)).resolves.toBe(false);
    expect(onDraftChange).not.toHaveBeenCalled();
  });

  it('goes to the session’s draft once the user has left the conversation', async () => {
    let refuse!: (value: boolean) => void;
    const onDraftChange = vi.fn();
    const { unmount } = renderComposer({ onSend: () => new Promise<boolean>((resolve) => { refuse = resolve; }), onDraftChange });
    await asrAvailable();
    const pending = hookMock.options!.send('Keep these words', VOICE_MESSAGE_METADATA);
    unmount();
    refuse(false);
    await expect(pending).resolves.toBe(false);
    expect(onDraftChange).toHaveBeenLastCalledWith('Keep these words');
  });
});

describe('locked voice surface GPU glow', () => {
  it('paints the static trough glow on the locked box so ::after breathes opacity without box-shadow animation', async () => {
    hookMock.state = { phase: 'locked', seconds: 4, text: 'Recording hands-free' };
    renderComposer();
    await waitFor(() => {
      const surface = document.querySelector<HTMLElement>('.voice-box-breathe');
      expect(surface).not.toBeNull();
      expect(surface!.className).toContain('shadow-glow-sm-mint');
      expect(surface!.className).not.toContain('shadow-glow-md-mint');
    });
  });
});

describe('readHeldRevisions wiring into hold-to-talk', () => {
  it('forwards readHeldRevisions through useHoldToTalk.sendMetadata and omits it when readHeldRevisions is unset', async () => {
    const onSend = vi.fn(() => true);
    const { rerender } = renderComposer({ onSend });
    await asrAvailable();
    expect(hookMock.options!.sendMetadata).toBeUndefined();

    let held: { message_id: string; revision: number } | null = { message_id: 'm1', revision: 1 };
    rerender(view({ onSend, readHeldRevisions: () => held && { held_revision: held } }));
    expect(hookMock.options!.sendMetadata?.()).toEqual({
      held_revision: { message_id: 'm1', revision: 1 },
    });

    held = null;
    expect(hookMock.options!.sendMetadata?.()).toBeUndefined();

    // Metadata passed by useHoldToTalk rides untouched onto onSend.
    await expect(
      hookMock.options!.send('spoken', {
        input: 'voice',
        held_revision: { message_id: 'm1', revision: 1 },
      }),
    ).resolves.toBe(true);
    expect(onSend).toHaveBeenCalledExactlyOnceWith('spoken', [], undefined, {
      input: 'voice',
      held_revision: { message_id: 'm1', revision: 1 },
    });
  });

  it('swallows a throwing readHeldRevisions so a hold press still sends its words without held_revision', async () => {
    const onSend = vi.fn(() => true);
    renderComposer({
      onSend,
      readHeldRevisions: () => {
        throw new Error('boom');
      },
    });
    await asrAvailable();

    expect(hookMock.options!.sendMetadata?.()).toBeUndefined();
    await expect(hookMock.options!.send('spoken safely', VOICE_MESSAGE_METADATA)).resolves.toBe(true);
    expect(onSend).toHaveBeenCalledExactlyOnceWith('spoken safely', [], undefined, {
      input: 'voice',
    });
    expect('held_revision' in (onSend.mock.calls[0][3] as Record<string, unknown>)).toBe(false);
  });
});
