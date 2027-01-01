// @vitest-environment jsdom
// A message read aloud, from the button to the last piece (ui/design: chat/read-aloud/*): what is asked for and when, what
// stands on the corner, and what ends it.
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ToastContext } from '../../context/ToastContext';
import type { WorkbenchMessage } from '../../context/ApiContext';
import { takeSound } from '../../lib/oneSound';
import { aloudInSight, loadReadAloud, readAloud, stopAloud } from '../../lib/readAloud';
import { claimVoiceCapture } from '../../lib/voiceRuntimeCore';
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
/** The messages whose button came into sight, as the host was told. */
let soon: string[];
let cut: number;
let answer: (piece: number) => { status: number; body?: object; count?: number } | Promise<never>;
let statusConsent: string | null;

beforeEach(async () => {
  await loadReadAloud();
  asked = [];
  soon = [];
  cut = 0;
  answer = () => ({ status: 200, count: 3 });
  statusConsent = 'granted';
  Player.locked = false;
  Player.inTap = false;
  Player.played = [];
  vi.stubGlobal('Audio', Player);
  let blobs = 0;
  vi.spyOn(URL, 'createObjectURL').mockImplementation((blob) => ((blob as Blob).type === 'audio/mpeg' ? SILENCE : `blob:${blobs++}`));
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined);
  vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
  net.fetch.mockReset().mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === '/api/asr/status') return { ok: true, json: async () => ({ available: true, consent: statusConsent, read_aloud: true }) };
    if (path === '/api/asr/consent') return { ok: true, json: async () => ({ ok: true }) };
    expect(path).toMatch(/^\/api\/sessions\/s\/messages\/(m|other)\/aloud$/);
    const { piece, ...more } = JSON.parse(init!.body as string);
    if ('soon' in more) {
      expect([piece, more]).toEqual([undefined, { soon: true }]);
      soon.push(path.split('/')[5]!);
      return { ok: true };
    }
    // The page names a message and a number, never a text.
    expect(more).toEqual({});
    init!.signal!.addEventListener('abort', () => { cut += 1; });
    asked.push(piece);
    const { status, body, count } = await answer(piece);
    return { ok: status === 200, json: async () => body, blob: async () => new Blob(['x']), headers: new Headers({ 'X-Aloud-Pieces': String(count) }) };
  });
  noteVoiceStatus({ available: true, consent: 'granted', read_aloud: true });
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
/** Recordings the page still holds. */
const live = () => {
  const of = (made: unknown[]) => made.filter((url) => url !== SILENCE) as string[];
  const gone = of(vi.mocked(URL.revokeObjectURL).mock.calls.map(([url]) => url));
  return of(vi.mocked(URL.createObjectURL).mock.results.map(({ value }) => value)).filter((url) => !gone.includes(url));
};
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

describe('the button comes into sight', () => {
  it('and the host is told, once in half a minute, until a press has used what it made ready', async () => {
    const now = vi.spyOn(performance, 'now');
    const look = async (at: number) => {
      now.mockReturnValue(at);
      cleanup();
      render(<Chat />);
      expect(soon).toHaveLength(before);
      openBar();
      await settle();
      const more = soon.length - before;
      before = soon.length;
      return more;
    };
    let before = 0;
    expect([await look(1e9), await look(1e9 + 29_999), await look(1e9 + 30_001)]).toEqual([1, 0, 1]);
    expect([new Set(soon), asked]).toEqual([new Set(['m']), []]);
    await act(async () => fireEvent.click(button()!));
    act(() => stopAloud());
    before = soon.length;
    expect(await look(1e9 + 30_002)).toBe(1);
  });

  it('but not while a press waits for its answer: that would take the open line from it', async () => {
    vi.spyOn(performance, 'now').mockReturnValue(3e9);
    let come!: () => void;
    answer = async () => {
      await new Promise<void>((resolve) => { come = resolve; });
      return { status: 200, count: 1 };
    };
    render(<Chat />);
    await press();
    expect([soon, asked]).toEqual([['m'], [0]]);
    aloudInSight('s', 'other');
    expect(soon).toEqual(['m']);
    come();
    await settle();
    aloudInSight('s', 'other');
    expect(soon).toEqual(['m', 'other']);
    // Nor does a stop before the answer leave it shut.
    act(() => stopAloud());
    await press();
    expect(asked).toEqual([0, 0]);
    act(() => stopAloud());
    come();
    await settle();
    aloudInSight('s', 'other');
    expect(soon).toEqual(['m', 'other', 'other']);
  });

  it('but not before he has allowed voice', async () => {
    vi.spyOn(performance, 'now').mockReturnValue(2e9);
    noteVoiceStatus({ available: true, consent: null, read_aloud: true });
    render(<Chat />);
    openBar();
    await settle();
    expect([button() !== null, soon]).toEqual([true, []]);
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
    ['the microphone, of the page, the App or a hold', () => claimVoiceCapture(() => {}).release()],
    ['a yes taken back in another window', () => noteVoiceStatus({ available: true, consent: 'declined', read_aloud: true })],
    ['avibe.bot no longer offering it', () => noteVoiceStatus({ available: false, consent: 'granted' })],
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
    // Nothing asks him anything, and nothing of it stays behind.
    expect([line(), screen.queryByRole('dialog')]).toEqual([null, null]);
    expect(live()).toEqual([]);
    await act(async () => { player().onended?.(); });
    expect(asked).toEqual([0, 1]);
  });

  it('goes from piece to piece without a gap where the next is here, and leaves nothing behind at the end', async () => {
    const sources: string[] = [];
    render(<Chat />);
    await press();
    let src = player().src;
    Object.defineProperty(player(), 'src', { configurable: true, get: () => src, set: (next: string) => { src = next; sources.push(next); } });
    await pieceEnds();
    await pieceEnds();
    await pieceEnds();
    expect([sources, sign(), live()]).toEqual([['blob:1', 'blob:2'], null, []]);
  });

  it('lets no sound and no state come after a stop that was quicker than the player', async () => {
    let start = () => {};
    render(<Chat />);
    openBar();
    vi.spyOn(Player.prototype, 'play').mockImplementationOnce(() => Promise.resolve()).mockImplementationOnce(() => new Promise((resolve) => { start = () => resolve(); }));
    fireEvent.click(button()!);
    await settle();
    expect(sign()).toBe('waiting');
    act(() => stopAloud());
    await press();
    const turned = player().onpause;
    start();
    await settle();
    expect([player().onpause === turned, sign(), asked]).toEqual([true, 'speaking', [0, 0, 1]]);
  });

  it('keeps nothing of a piece that comes after the stop', async () => {
    let come = () => {};
    answer = (piece) => (piece === 1 ? new Promise((resolve) => { come = () => resolve({ status: 200, count: 3 } as never); }) : { status: 200, count: 3 });
    render(<Chat />);
    await press();
    act(() => stopAloud());
    await settle();
    come();
    await settle();
    expect(vi.mocked(URL.revokeObjectURL).mock.calls.flat()).toContain('blob:1');
    expect([sign(), live()]).toEqual([null, []]);
  });

  it('does not begin while he is recording, and says so', async () => {
    const take = claimVoiceCapture(() => {});
    render(<Chat />);
    await press();
    expect([sign(), line(), asked, Player.played]).toEqual([null, 'chat.aloud.recording', [], []]);
    take.release();
    await press();
    expect(sign()).toBe('speaking');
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

  it('goes on from where the phone refused, and forgets that for another message', async () => {
    render(<Chat />);
    await press();
    Player.locked = true;
    await pieceEnds();
    expect([line(), asked, live()]).toEqual(['chat.aloud.failed', [0, 1], ['blob:1']]);
    await press();
    expect([asked, Player.played, sign()]).toEqual([[0, 1, 2], ['blob:0', 'blob:1'], 'speaking']);
    await pieceEnds();
    expect([line(), live()]).toEqual(['chat.aloud.failed', ['blob:2']]);
    act(() => readAloud('s', { ...WORDS, id: 'other' }));
    expect(live()).toEqual([]);
  });
});

describe('no longer offered', () => {
  it('takes the buttons away at the next press', async () => {
    noteVoiceStatus({ available: true, consent: 'granted', read_aloud: true });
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

describe('the one answer to voice', () => {
  const question = () => screen.queryByText('voice.consent.both.title');
  const choose = async (name: string) => {
    fireEvent.click(screen.getByRole('button', { name: `voice.consent.${name}` }));
    await settle();
  };
  const told = () => net.fetch.mock.calls.filter(([path]) => path === '/api/asr/consent').map(([, init]) => JSON.parse(init.body));
  const stands = (consent: string | null) => {
    statusConsent = consent;
    noteVoiceStatus({ available: true, consent, read_aloud: true });
  };

  it('given at the microphone, it is not asked for again', async () => {
    stands('granted');
    render(<Chat />);
    await press();
    expect([question(), sign(), told()]).toEqual([null, 'speaking', []]);
  });

  it('is asked for at the first press where there is none, before anything goes, and a yes reads at once', async () => {
    stands(null);
    render(<Chat />);
    await press();
    expect([question() !== null, screen.queryByText('voice.consent.both.body') !== null, asked]).toEqual([true, true, []]);
    await choose('allow');
    expect([told(), sign(), asked[0]]).toEqual([[{ choice: 'granted' }], 'speaking', 0]);
    act(() => stopAloud());
    await press();
    expect(question()).toBeNull();
  });

  it('a no reads nothing, and the next press asks again, as at the microphone', async () => {
    stands(null);
    render(<Chat />);
    await press();
    await choose('deny');
    expect([told(), sign(), line(), asked]).toEqual([[{ choice: 'declined' }], null, null, []]);
    await press();
    expect([question() !== null, sign(), line(), asked]).toEqual([true, null, null, []]);
  });

  it.each([[null], ['declined']])('is the host\'s, where this page held an older yes (%s)', async (now) => {
    statusConsent = now;
    answer = () => ({ status: 403, body: { code: 'voice_consent_required' } });
    render(<Chat />);
    await press();
    expect([sign(), question() !== null, line()]).toEqual([null, true, null]);
    answer = () => ({ status: 200, count: 1 });
    await choose('allow');
    expect([sign(), asked]).toEqual(['speaking', [0, 0]]);
  });
});
