/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { nextBotActivityReadOrder, type Bot } from '@/lib/bots';
import { DENIED_INSTANCE_CAPABILITIES, OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

import { PartnerSettingsRows } from './PartnerSettingsRows';
import { usePartnerVoice } from './usePartnerVoice';
import { VoiceSheet } from './VoiceSheet';

const mocks = vi.hoisted(() => ({
  language: 'zh-CN',
  updateBot: vi.fn(),
  hardware: vi.fn(),
}));
vi.mock('@/context/ApiContext', async () => ({
  ...(await vi.importActual<object>('@/context/ApiContext')),
  useApi: () => mocks,
}));
vi.mock('@/components/settings/experimental/voiceboxApi', () => ({ voiceboxApi: { get: mocks.hardware } }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: mocks.language, resolvedLanguage: mocks.language } }),
}));

/** The browser's own player: a test says when a sound breaks or ends. */
class FakeAudio {
  static last: FakeAudio;
  src = '';
  onended: (() => void) | null = null;
  onerror: (() => void) | null = null;
  play = vi.fn(() => Promise.resolve());
  pause = vi.fn();
  constructor() { FakeAudio.last = this; }
}

const bot = (voice?: string): Bot => ({
  handle: 'cso', display_name: 'CSO', avatar: null, role: '', agent_name: 'cso', session_id: 'ses_cso',
  builtin: false, hide_details: true, ...(voice ? { voice } : {}),
});
const refresh = vi.fn(async () => undefined);
const roster = (order: number) => ({
  rosterReadOrder: order, refresh, afterWrite: async () => undefined, displayName: (each: Bot) => each.display_name,
}) as unknown as BotsState;

function Settings({ of, canEdit }: { of: Bot; canEdit: boolean }) {
  const voice = usePartnerVoice(of, canEdit);
  return (
    <>
      <PartnerSettingsRows voice={voice.entry} memoryFolder={{ kind: 'hidden' }} chatApps={{ kind: 'hidden' }} />
      {voice.sheet && <VoiceSheet {...voice.sheet} />}
    </>
  );
}
const page = (of: Bot, { canEdit = true, owner = true, order = nextBotActivityReadOrder() } = {}) => (
  <InstanceAuthorizationContext.Provider value={{ capabilities: owner ? OWNER_INSTANCE_CAPABILITIES : DENIED_INSTANCE_CAPABILITIES } as never}>
    <BotsContext.Provider value={roster(order)}><Settings of={of} canEdit={canEdit} /></BotsContext.Provider>
  </InstanceAuthorizationContext.Provider>
);

const DEFAULT = 'longanlingxin_v3.1';
const HUAN = 'longanhuan_v3.1';
const FENGYUE = 'longanfengyue_v3.1';
const NANCHUAN = 'xunanchuan_v3.1';
const row = () => document.querySelector<HTMLElement>('[data-partner-voice]');
const voice = (id: string) => document.querySelector<HTMLElement>(`[data-voice="${id}"]`)!;
const tap = (id: string) => act(async () => { fireEvent.click(voice(id)); });
const chosen = () => document.querySelector('[aria-checked="true"]')?.getAttribute('data-voice');
const speaking = () => document.querySelector('[data-voice-state="speaking"]')?.getAttribute('data-voice') ?? null;
const where = () => document.querySelector('[data-voice-where]')!.textContent;
const openSheet = async () => { await act(async () => { fireEvent.click(row()!); }); };

beforeEach(() => {
  mocks.language = 'zh-CN';
  refresh.mockClear();
  mocks.updateBot.mockReset().mockImplementation(async (_handle, { voice: id }) => bot(id));
  mocks.hardware.mockReset().mockResolvedValue({ installed: true, paired: true, binding: { confirmed: true } });
  vi.stubGlobal('Audio', FakeAudio);
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('a partner has a voice of its own', () => {
  it('speaks and chooses at one tap, stops at the second, and the row bears the new name', async () => {
    render(page(bot(DEFAULT)));
    expect(row()!.textContent).toContain('bots.voice.names.lingxin');
    await openSheet();
    expect(chosen()).toBe(DEFAULT);

    // The sound begins inside the tap: WebKit lets none out later.
    fireEvent.click(voice(NANCHUAN));
    expect(FakeAudio.last.play).toHaveBeenCalledTimes(1);
    expect(FakeAudio.last.src).toContain('xunanchuan.zh');
    await act(async () => undefined);
    expect([speaking(), chosen()]).toEqual([NANCHUAN, NANCHUAN]);
    expect(mocks.updateBot.mock.calls).toEqual([['cso', { voice: NANCHUAN }]]);

    await tap(NANCHUAN);
    expect([speaking(), chosen()]).toEqual([null, NANCHUAN]);
    expect(mocks.updateBot).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByText('common.close'));
    expect(row()!.textContent).toContain('bots.voice.names.nanchuan');
  });

  it('speaks English to who does not read Chinese', async () => {
    mocks.language = 'fr';
    render(page(bot(DEFAULT)));
    await openSheet();
    await tap(HUAN);
    expect(FakeAudio.last.src).toContain('longanhuan.en');
  });

  it('saves one after another and only the last one waiting, with the mark where he tapped', async () => {
    const answers: (() => void)[] = [];
    mocks.updateBot.mockImplementation((_handle, { voice: id }) => new Promise((resolve) => answers.push(() => resolve(bot(id)))));
    const { rerender } = render(page(bot(DEFAULT)));
    await openSheet();
    for (const id of [HUAN, FENGYUE, NANCHUAN]) await tap(id);
    expect(mocks.updateBot.mock.calls.map(([, sent]) => sent.voice)).toEqual([HUAN]);
    await act(async () => answers[0]());
    // The list comes in with the first one: the mark does not jump back to it.
    rerender(page(bot(HUAN)));
    expect(chosen()).toBe(NANCHUAN);
    await act(async () => answers[1]());
    expect(mocks.updateBot.mock.calls.map(([, sent]) => sent.voice)).toEqual([HUAN, NANCHUAN]);
    expect(chosen()).toBe(NANCHUAN);
    // A list read after that is what counts: another device chose since.
    rerender(page(bot(FENGYUE)));
    expect(chosen()).toBe(FENGYUE);
  });

  it('goes back to the voice before when it was not saved, and its row says so', async () => {
    render(page(bot(DEFAULT)));
    await openSheet();
    await tap(HUAN);
    mocks.updateBot.mockRejectedValueOnce(new Error('away'));
    await tap(FENGYUE);
    expect(chosen()).toBe(HUAN);
    expect(voice(FENGYUE).textContent).toContain('bots.voice.unsaved');
    // It still speaks: the tap its row asks for tries again, and does not only stop it.
    expect(speaking()).toBe(FENGYUE);
    await tap(FENGYUE);
    expect([speaking(), chosen()]).toEqual([FENGYUE, FENGYUE]);
    expect(document.body.textContent).not.toContain('bots.voice.unsaved');
  });

  it('is silent once closed, and a save that fails after that is not told at the next opening', async () => {
    let refuse = () => {};
    mocks.updateBot.mockImplementationOnce(() => new Promise((_resolve, reject) => { refuse = () => reject(new Error('away')); }));
    render(page(bot(DEFAULT)));
    await openSheet();
    await tap(HUAN);
    FakeAudio.last.pause.mockClear();
    fireEvent.click(screen.getByText('common.close'));
    expect(FakeAudio.last.pause).toHaveBeenCalled();
    await act(async () => refuse());
    expect(row()!.textContent).toContain('bots.voice.names.lingxin');
    await openSheet();
    expect([speaking(), chosen()]).toEqual([null, DEFAULT]);
    expect(document.body.textContent).not.toContain('bots.voice.unsaved');
  });

  it('reads the list once more after saving: another device may have chosen while the answer was on its way', async () => {
    let answer = () => {};
    mocks.updateBot.mockImplementationOnce(() => new Promise((resolve) => { answer = () => resolve(bot(HUAN)); }));
    const { rerender } = render(page(bot(DEFAULT)));
    await openSheet();
    await tap(HUAN);
    rerender(page(bot(FENGYUE)));
    await act(async () => answer());
    expect(refresh).toHaveBeenCalledTimes(1);
    rerender(page(bot(FENGYUE)));
    expect(chosen()).toBe(FENGYUE);
  });

  it('is chosen all the same when its sample cannot be played', async () => {
    render(page(bot(DEFAULT)));
    await openSheet();
    await tap(HUAN);
    const cutOff = FakeAudio.last.onerror!;
    await tap(NANCHUAN);
    // What the sound that was cut off reports is not this one's failure.
    act(() => cutOff());
    expect(speaking()).toBe(NANCHUAN);
    act(() => FakeAudio.last.onerror!());
    expect([speaking(), chosen()]).toEqual([null, NANCHUAN]);
    expect(voice(NANCHUAN).textContent).toContain('bots.voice.failed');
  });

  it.each([
    ['connected', () => Promise.resolve({ installed: true, paired: true, binding: { confirmed: true } }), 'bots.voice.where'],
    ['none', () => Promise.resolve({ installed: false, reason: null }), 'bots.voice.whereOff'],
    ['not read', () => Promise.reject(new Error('away')), 'bots.voice.where'],
  ] as const)('says where one hears it: %s', async (_case, answer, line) => {
    mocks.hardware.mockImplementation(answer);
    render(page(bot(DEFAULT)));
    await openSheet();
    expect(where()).toBe(line);
  });

  it('asks nothing for who is not the Owner', async () => {
    render(page(bot(DEFAULT), { owner: false }));
    await openSheet();
    expect(where()).toBe('bots.voice.where');
    expect(mocks.hardware).not.toHaveBeenCalled();
  });

  it('is only read by who may not change the partner, and absent on an Avibe without voices', () => {
    const { rerender } = render(page(bot(NANCHUAN), { canEdit: false }));
    expect(row()!.tagName).not.toBe('BUTTON');
    expect(row()!.textContent).toContain('bots.voice.names.nanchuan');
    rerender(page(bot()));
    expect(row()).toBeNull();
  });
});
