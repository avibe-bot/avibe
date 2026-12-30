// @vitest-environment jsdom
// A message read aloud, from the button to the last piece (ui/design: chat/read-aloud/*): what is asked for and when, what
// stands on the corner, and what ends it.
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ToastContext } from '../../context/ToastContext';
import type { WorkbenchMessage } from '../../context/ApiContext';
import { takeSound } from '../../lib/oneSound';
import { stopAloud } from '../../lib/readAloud';
import { closeVoiceConsent, noteVoiceStatus } from '../../lib/voiceConsent';
import { VoiceConsentHost } from '../voice/VoiceConsent';
import { MessageActions } from './MessageActions';
import { MessageMarks } from './MessageMarks';

const net = vi.hoisted(() => ({ fetch: vi.fn() }));
vi.mock('../../lib/apiFetch', () => ({ apiFetch: net.fetch }));
vi.mock('../../lib/avibeFetch', () => ({ primeCloudToken: vi.fn() }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string, more?: { date?: string }) => (more?.date === undefined ? key : `${key} ${more.date}`), i18n: { language: 'zh', resolvedLanguage: 'zh' } }),
}));

const SILENCE = 'blob:silence';
/** The page's one player. `locked`: the phone refuses every start that is not in a tap. */
class Player {
  static all: Player[] = [];
  static locked = false;
  static inTap = false;
  static played: string[] = [];
  src = '';
  loop = false;
  ended = false;
  paused = true;
  onended: (() => void) | null = null;
  onpause: (() => void) | null = null;
  onerror: (() => void) | null = null;
  constructor() { Player.all.push(this); }
  play() {
    if (Player.locked && !Player.inTap) return Promise.reject(new DOMException('no tap', 'NotAllowedError'));
    this.paused = false;
    this.ended = false;
    if (this.src !== SILENCE) Player.played.push(this.src);
    return Promise.resolve();
  }
  pause() {
    if (this.paused) return;
    this.paused = true;
    this.onpause?.();
  }
}
const player = () => Player.all.at(-1)!;
const settle = () => act(async () => { for (let i = 0; i < 12; i += 1) await Promise.resolve(); });
const pieceEnds = async () => {
  player().ended = true;
  player().paused = true;
  player().onpause?.();
  player().onended?.();
  await settle();
};

const WORDS = { id: 'm', session_id: 's', author: 'agent', type: 'result', platform: 'avibe', text: '你好。' } as WorkbenchMessage;
/** Which pieces were asked for, and how each is answered. */
let asked: number[];
let cut: number;
let answer: (piece: number) => { status: number; body?: object; count?: number } | Promise<never>;
let statusConsent: string | null;

beforeEach(() => {
  asked = [];
  cut = 0;
  answer = () => ({ status: 200, count: 3 });
  statusConsent = 'granted';
  Player.locked = false;
  Player.inTap = false;
  Player.played = [];
  vi.stubGlobal('Audio', Player);
  let blobs = 0;
  vi.spyOn(URL, 'createObjectURL').mockImplementation((blob) => ((blob as Blob).type === 'audio/wav' ? SILENCE : `blob:${blobs++}`));
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined);
  vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
  net.fetch.mockReset().mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === '/api/asr/status') return { ok: true, json: async () => ({ available: true, consent: 'granted', read_aloud: { consent: statusConsent } }) };
    if (path === '/api/asr/consent') return { ok: true, json: async () => ({ ok: true }) };
    expect(path).toBe('/api/sessions/s/messages/m/aloud');
    const { piece, ...more } = JSON.parse(init!.body as string);
    // The page names a message and a number, never a text.
    expect(more).toEqual({});
    init!.signal!.addEventListener('abort', () => { cut += 1; });
    asked.push(piece);
    const { status, body, count } = await answer(piece);
    return { ok: status === 200, json: async () => body, blob: async () => new Blob(['x']), headers: new Headers({ 'X-Aloud-Pieces': String(count) }) };
  });
  noteVoiceStatus({ available: true, consent: 'granted', read_aloud: { consent: 'granted' } });
  closeVoiceConsent();
});
afterEach(() => {
  cleanup();
  act(() => stopAloud());
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const Chat = ({ message = WORDS, aloud = true, room = 's' }: { message?: WorkbenchMessage; aloud?: boolean; room?: string }) => {
  const scroller = { current: null as HTMLDivElement | null };
  return (
    <ToastContext.Provider value={{ showToast: vi.fn() }}>
      <div ref={scroller}>
        <div data-message-id="m"><div data-message-bubble="" data-testid="bubble">{message.text}</div></div>
      </div>
      <MessageMarks own={false} messageId={message.id} />
      <MessageActions scrollRef={scroller} messageById={new Map([['m', message]])} pickFor={null} onPickFor={vi.fn()} onReact={vi.fn()} aloud={aloud} todoPlace={{ sessionId: room } as never} />
      <VoiceConsentHost />
    </ToastContext.Provider>
  );
};
const openBar = () => fireEvent.click(screen.getByTestId('bubble'), { clientX: 10, clientY: 10 });
const button = () => screen.queryByRole('toolbar')?.querySelector<HTMLElement>('[data-bar-read]') ?? null;
const press = async () => {
  openBar();
  Player.inTap = true;
  fireEvent.click(button()!);
  Player.inTap = false;
  await settle();
};
const sign = () => document.querySelector<HTMLElement>('[data-aloud]')?.dataset.aloud ?? null;
const line = () => document.querySelector<HTMLElement>('[data-aloud-line]')?.textContent ?? null;

describe('the button', () => {
  it('stands last in the bar of a partner\'s message, and becomes the one that stops it', async () => {
    render(<Chat />);
    await press();
    expect(sign()).toBe('speaking');
    openBar();
    expect(button()!.textContent).toBe('chat.aloud.stop');
    expect([...screen.getByRole('toolbar').querySelectorAll('button')].at(-1)).toBe(button());
    fireEvent.click(button()!);
    expect(sign()).toBeNull();
  });

  it.each([
    ['for who may only look', { aloud: false }],
    ['under his own words', { message: { ...WORDS, author: 'user', type: 'user' } as WorkbenchMessage }],
    ['under a table alone', { message: { ...WORDS, text: '| a |\n|---|\n| 1 |' } }],
    ['under code alone', { message: { ...WORDS, text: '```py\nprint(1)\n```' } }],
  ])('does not stand there %s', (_name, props) => {
    render(<Chat {...props} />);
    openBar();
    expect(button()).toBeNull();
  });

  it('does not stand there where this Avibe offers no voice, or is older', () => {
    noteVoiceStatus({ available: true, consent: 'granted' });
    render(<Chat />);
    openBar();
    expect(button()).toBeNull();
  });
});

describe('reading', () => {
  it('asks for the next piece only while one plays, to the end', async () => {
    let come = (_: { status: number; count: number }) => {};
    answer = (piece) => (piece === 0 ? new Promise((resolve) => { come = resolve as typeof come; }) as Promise<never> : { status: 200, count: 3 });
    render(<Chat />);
    await press();
    expect([sign(), asked]).toEqual(['waiting', [0]]);
    // Opened by the tap itself, on nothing.
    expect([player().src, player().paused, player().loop]).toEqual([SILENCE, false, true]);
    come({ status: 200, count: 3 });
    await settle();
    expect([sign(), asked]).toEqual(['speaking', [0, 1]]);
    await pieceEnds();
    expect(asked).toEqual([0, 1, 2]);
    await pieceEnds();
    expect([asked, sign()]).toEqual([[0, 1, 2], 'speaking']);
    await pieceEnds();
    expect([asked, sign(), Player.played.length]).toEqual([[0, 1, 2], null, 3]);
    expect(Player.all).toHaveLength(1);
  });

  it.each<[string, (view: ReturnType<typeof render>) => void]>([
    ['a tap on the bars', () => fireEvent.click(document.querySelector('[data-aloud]')!)],
    ['the microphone', () => takeSound()],
    ['a sample of a voice', () => takeSound(vi.fn())],
    ['a call, or the button of a headset', () => player().pause()],
    ['another chat', (view) => view.rerender(<Chat room="other" />)],
    ['leaving the chat', (view) => view.unmount()],
    ['a film that begins', () => {
      const film = document.body.appendChild(document.createElement('video'));
      film.dispatchEvent(new Event('play'));
      film.remove();
    }],
  ])('ends with %s, and asks for nothing more', async (_name, end) => {
    const view = render(<Chat />);
    await press();
    expect([sign(), asked]).toEqual(['speaking', [0, 1]]);
    act(() => end(view));
    await settle();
    expect([sign(), player().paused, cut]).toEqual([null, true, 2]);
    await act(async () => { player().onended?.(); });
    expect(asked).toEqual([0, 1]);
  });

  it('ends what sounded before it', async () => {
    const before = vi.fn();
    takeSound(before);
    render(<Chat />);
    await press();
    expect(before).toHaveBeenCalledOnce();
  });

  it.each([
    [429, { code: 'voice_used_up', again_on: '2027-01-01' }, 'chat.aloud.usedUp 1 月 1 日'],
    [422, { code: 'nothing_to_read' }, 'chat.aloud.nothing'],
    [502, { code: 'voice_failed' }, 'chat.aloud.failed'],
  ])('says why it could not (%i), for four seconds', async (status, body, words) => {
    vi.useFakeTimers();
    answer = (piece) => (piece === 0 ? { status: 200, count: 2 } : { status, body });
    render(<Chat />);
    await press();
    // Known already, but the piece before it is still being heard.
    expect([sign(), line()]).toEqual(['speaking', null]);
    await pieceEnds();
    expect([sign(), line()]).toEqual([null, words]);
    act(() => void vi.advanceTimersByTime(3900));
    expect(line()).toBe(words);
    act(() => void vi.advanceTimersByTime(200));
    expect(line()).toBeNull();
  });

  it('keeps a piece the phone would not start, and plays it in the next tap', async () => {
    Player.locked = true;
    answer = () => ({ status: 200, count: 1 });
    render(<Chat />);
    await press();
    expect([line(), Player.played]).toEqual(['chat.aloud.failed', []]);
    await press();
    expect([asked, Player.played, sign()]).toEqual([[0], ['blob:0'], 'speaking']);
  });
});

describe('voice switched off for this Avibe', () => {
  it('takes the buttons away at the next press', async () => {
    noteVoiceStatus({ available: true, consent: 'granted', read_aloud: { consent: 'granted' } });
    const answered = net.fetch.getMockImplementation()!;
    net.fetch.mockImplementation(async (path: string, init?: RequestInit) => (path === '/api/asr/status'
      ? { ok: true, json: async () => ({ available: false, consent: 'granted' }) } : answered(path, init)));
    answer = () => ({ status: 503, body: { code: 'voice_unavailable' } });
    render(<Chat />);
    await press();
    expect([sign(), line()]).toEqual([null, 'chat.aloud.failed']);
    openBar();
    expect(button()).toBeNull();
  });
});

describe('whether its text may go to the service that speaks it', () => {
  const says = (name: string) => screen.queryByText(`voice.consent.both.${name}`);
  const choose = async (name: string) => {
    fireEvent.click(screen.getByRole('button', { name: `voice.consent.${name}` }));
    await settle();
  };
  const told = () => net.fetch.mock.calls.filter(([path]) => path === '/api/asr/consent').map(([, init]) => JSON.parse(init.body));

  beforeEach(() => noteVoiceStatus({ available: true, consent: 'granted', read_aloud: { consent: null } }));

  it('is asked at the first press, before anything goes, and a yes reads at once and is for both', async () => {
    render(<Chat />);
    await press();
    expect([says('title') !== null, says('body') !== null, asked]).toEqual([true, true, []]);
    await choose('allow');
    expect(told()).toEqual([{ choice: 'granted', about: 'both' }]);
    expect([sign(), asked[0]]).toEqual(['speaking', 0]);
    act(() => stopAloud());
    await press();
    expect(says('title')).toBeNull();
  });

  it('a no reads nothing and leaves the voice input as it was', async () => {
    render(<Chat />);
    await press();
    await choose('deny');
    expect(told()).toEqual([{ choice: 'declined', about: 'read_aloud' }]);
    expect([sign(), asked]).toEqual([null, []]);
    await press();
    expect(says('title')).not.toBeNull();
  });

  it('is asked again where the host knows of no yes, though this page held one', async () => {
    noteVoiceStatus({ available: true, consent: 'granted', read_aloud: { consent: 'granted' } });
    statusConsent = null;
    answer = () => ({ status: 403, body: { code: 'read_aloud_consent_required' } });
    render(<Chat />);
    await press();
    expect([sign(), line(), says('title') !== null]).toEqual([null, null, true]);
  });
});
