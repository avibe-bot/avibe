/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import type { Bot, BotRemovalCounts } from '@/lib/bots';
import { RemoveBotDialog } from './RemoveBotDialog';

const api = vi.hoisted(() => ({ getBotRemovalCounts: vi.fn(), removeBot: vi.fn() }));
vi.mock('../../../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('../../../context/BotsContext', () => ({ useBots: () => ({ afterWrite: vi.fn(), displayName: (bot: Bot) => bot.display_name }) }));
vi.mock('../../../context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));

const bot = { handle: 'cso', display_name: 'Security' } as Bot;
const none: BotRemovalCounts = { waits: 0, stoppedCommands: 0, groups: 0, direct: 0, topics: 0 };

async function ask(lng: 'zh' | 'en' = 'zh') {
  const i18n = createInstance();
  await i18n.init({ lng, resources: { en: { translation: en }, zh: { translation: zh } }, interpolation: { escapeValue: false } });
  return render(<I18nextProvider i18n={i18n}><RemoveBotDialog bot={bot} open onOpenChange={vi.fn()} /></I18nextProvider>);
}
const confirm = () => screen.getByRole('button', { name: /移出伙伴|Remove from Bots/ }) as HTMLButtonElement;
const stops = () => [...document.querySelectorAll('[data-bot-removal-stops] p')].map((p) => p.textContent);

beforeEach(() => {
  api.getBotRemovalCounts.mockReset();
  api.removeBot.mockReset().mockResolvedValue(undefined);
});
afterEach(() => { cleanup(); vi.useRealTimers(); });

describe('the question before a Bot is removed', () => {
  it.each<[Partial<BotRemovalCounts>, string[]]>([
    [{ waits: 14, groups: 2, direct: 1 }, ['它约的 14 件定时和等待会停下，2 个群和 1 个私聊里不再有人回答。']],
    [{ waits: 14, groups: 2, direct: 1, topics: 3 }, ['它约的 14 件定时和等待会停下，2 个群、1 个私聊和 3 个话题里不再有人回答。']],
    [{ groups: 2, topics: 3 }, ['2 个群和 3 个话题里不再有人回答。']],
    [{ topics: 3 }, ['3 个话题里不再有人回答。']],
    [{ waits: 14 }, ['它约的 14 件定时和等待会停下。']],
    [{ groups: 2 }, ['2 个群里不再有人回答。']],
    [{ direct: 1 }, ['1 个私聊里不再有人回答。']],
    [{ waits: 3, stoppedCommands: 1 }, ['它约的 3 件定时和等待会停下。', '1 个正在跑的命令会停掉，不会再开始。']],
    [{}, []],
  ])('says what stops and leaves out what is zero: %j', async (counts, sentences) => {
    api.getBotRemovalCounts.mockResolvedValue({ ...none, ...counts });
    await ask();
    await waitFor(() => expect(confirm().disabled).toBe(false));
    expect(stops()).toEqual(sentences);
  });

  it('counts one and many in English', async () => {
    api.getBotRemovalCounts.mockResolvedValue({ waits: 1, stoppedCommands: 1, groups: 1, direct: 2, topics: 1 });
    await ask('en');
    await waitFor(() => expect(stops()).toEqual([
      'The 1 Task or Watch it set stops, and no one answers any more in 1 group, 2 direct chats and 1 topic.',
      '1 running command will be stopped and will not start again.',
    ]));
  });

  it('cannot be confirmed before it has said so, and removes only then', async () => {
    let answer!: (counts: BotRemovalCounts) => void;
    api.getBotRemovalCounts.mockReturnValue(new Promise<BotRemovalCounts>((resolve) => { answer = resolve; }));
    await ask();
    fireEvent.click(confirm());
    expect(api.removeBot).not.toHaveBeenCalled();

    await act(async () => answer({ ...none, waits: 2 }));
    // What has just appeared under his finger is not confirmed by it.
    expect(stops()).toHaveLength(1);
    fireEvent.click(confirm());
    expect(api.removeBot).not.toHaveBeenCalled();
    await waitFor(() => expect(confirm().disabled).toBe(false));
    fireEvent.click(confirm());
    await waitFor(() => expect(api.removeBot).toHaveBeenCalledWith('cso'));
  });

  it('asks without the numbers when the server cannot say them', async () => {
    api.getBotRemovalCounts.mockRejectedValue(new Error('not found'));
    await ask();
    await waitFor(() => expect(confirm().disabled).toBe(false));
    expect(stops()).toEqual([]);
  });

  it('does not wait for them for ever', async () => {
    api.getBotRemovalCounts.mockReturnValue(new Promise(() => {}));
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    await ask();
    expect(confirm().disabled).toBe(true);
    act(() => { vi.advanceTimersByTime(2_000); });
    act(() => { vi.advanceTimersByTime(1); });
    expect(confirm().disabled).toBe(false);
  });

  it('never shows one Bot’s numbers under the name of another', async () => {
    api.getBotRemovalCounts.mockResolvedValueOnce({ ...none, waits: 14 }).mockReturnValueOnce(new Promise(() => {}));
    const view = await ask();
    await waitFor(() => expect(confirm().disabled).toBe(false));
    const i18n = createInstance();
    await i18n.init({ lng: 'zh', resources: { zh: { translation: zh } }, interpolation: { escapeValue: false } });
    view.rerender(<I18nextProvider i18n={i18n}><RemoveBotDialog bot={{ handle: 'product', display_name: 'Product' } as Bot} open onOpenChange={vi.fn()} /></I18nextProvider>);
    expect(screen.getByText('把Product移出伙伴？')).toBeTruthy();
    expect(stops()).toEqual([]);
    expect(confirm().disabled).toBe(true);
  });
});
