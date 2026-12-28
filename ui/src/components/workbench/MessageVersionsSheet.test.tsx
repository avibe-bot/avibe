// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ApiError } from '../../context/ApiContext';
import zh from '../../i18n/zh.json';
import type { MessageVersion, MessageVersions } from '../../lib/apiClient/types/sessions';
import { RewrittenMark } from './RewrittenParts';

const getMessageVersions = vi.fn<(sessionId: string, messageId: string) => Promise<MessageVersions>>();
const api = { getMessageVersions };
vi.mock('../../context/ApiContext', async (original) => ({
  ...(await original<typeof import('../../context/ApiContext')>()),
  useApi: () => api,
}));

const i18n = createInstance();
void i18n.use(initReactI18next).init({ lng: 'zh', resources: { zh: { translation: zh } }, interpolation: { escapeValue: false } });

const WORDS = ['周一发，三张图', '周一发，四张图', '周一发，五张图', '周一发，六张图'];
const version = (n: number, over: Partial<MessageVersion> = {}): MessageVersion => ({
  revision: n, at: new Date(2026, 11, 20, 15, 44, n).toISOString(), text: WORDS[n - 1], content: {}, ...over,
});
const answer = (versions: MessageVersion[], total = versions.length): MessageVersions => ({ message_id: 'm1', total, versions });

const mark = (revision: number, belowButtons = false) => (
  <I18nextProvider i18n={i18n}>
    <RewrittenMark sessionId="ses_1" messageId="m1" revision={revision} news={false} belowButtons={belowButtons} />
  </I18nextProvider>
);
const page = () => document.querySelector('[data-version-page]')!;
const title = () => screen.getByRole('dialog').querySelector('h2, [aria-live]')!.textContent;
const segments = () => Array.from(document.querySelectorAll<HTMLElement>('[data-version-segment]')).map((each) => each.dataset.versionSegment);
async function open(revision = 3) {
  const view = render(mark(revision));
  fireEvent.click(screen.getByRole('button', { name: '改过' }));
  await screen.findByRole('slider');
  return view;
}

afterEach(() => {
  cleanup();
  getMessageVersions.mockReset();
});

describe('the earlier versions of a rewritten message', () => {
  it('reads nothing before the tap, opens on the newest with its change marked, and goes back to the first', async () => {
    getMessageVersions.mockResolvedValue(answer([version(1), version(2), version(3)]));
    render(mark(3));
    expect(getMessageVersions).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '改过' }));
    await screen.findByRole('slider');
    expect(getMessageVersions).toHaveBeenCalledExactlyOnceWith('ses_1', 'm1');
    expect(title()).toBe('第 3 版，共 3 版2026-12-20 15:44:03');
    expect([page().querySelector('del')?.textContent, page().querySelector('ins')?.textContent]).toEqual(['四', '五']);
    expect(screen.getByRole('button', { name: '下一版' }).getAttribute('aria-disabled')).toBe('true');

    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'ArrowLeft' });
    const older = screen.getByRole('button', { name: '上一版' }) as HTMLButtonElement;
    fireEvent.click(older);
    expect(title()).toContain('第 1 版，共 3 版');
    expect(page().textContent).toBe(WORDS[0]);
    // At the end it says so and stays focusable: a disabled button would take the arrow keys with it.
    expect([older.getAttribute('aria-disabled'), older.disabled]).toEqual(['true', false]);
    fireEvent.click(older);
    expect(title()).toContain('第 1 版，共 3 版');
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'ArrowRight' });
    expect(title()).toContain('第 2 版，共 3 版');
  });

  it('moves nothing when a version arrives while it is open: the way forward turns mint until he goes there', async () => {
    getMessageVersions.mockResolvedValueOnce(answer([version(1), version(2), version(3)]));
    const view = await open();
    getMessageVersions.mockResolvedValueOnce(answer([version(1), version(2), version(3), version(4)]));
    view.rerender(mark(4));
    await waitFor(() => expect(title()).toContain('第 3 版，共 4 版'));
    expect(page().querySelector('ins')?.textContent).toBe('五');
    expect(segments()).toEqual(['', '', 'here', 'new']);
    expect(document.querySelector('[data-version-news]')).not.toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '下一版' }));
    expect(segments()).toEqual(['', '', '', 'here']);
    expect(document.querySelector('[data-version-news]')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '上一版' }));
    expect(segments()).toEqual(['', '', 'here', '']);
  });

  it('keeps the newer answer when two reads cross, and stays on his version when the oldest drops out', async () => {
    const answers: ((value: MessageVersions) => void)[] = [];
    getMessageVersions.mockResolvedValueOnce(answer([version(1), version(2)]));
    const view = await open(2);
    getMessageVersions.mockImplementation(() => new Promise((resolve) => answers.push(resolve)));
    view.rerender(mark(3));
    view.rerender(mark(4));
    await act(async () => answers[1](answer([version(2), version(3), version(4)], 4)));
    await act(async () => answers[0](answer([version(1), version(2), version(3)])));
    // 50 is all the server sends: the count still says which version of how many this is.
    expect(title()).toContain('第 2 版，共 4 版');
    expect(segments()).toEqual(['here', 'new', 'new']);
  });

  it('stays where he is when the newest wording only gets another number, and tells two of one moment apart', async () => {
    const same = version(1).at;
    getMessageVersions.mockResolvedValueOnce(answer([version(1), version(2, { at: same }), version(3)]));
    const view = await open();
    getMessageVersions.mockResolvedValueOnce(answer([version(1), version(2, { at: same }), version(3, { revision: 23 })]));
    await act(async () => view.rerender(mark(23)));
    expect(title()).toContain('第 3 版，共 3 版');
    expect(segments()).toEqual(['', '', 'here']);
    fireEvent.click(screen.getByRole('button', { name: '上一版' }));
    expect(title()).toContain('第 2 版，共 3 版');
    fireEvent.click(screen.getByRole('button', { name: '上一版' }));
    expect(title()).toContain('第 1 版，共 3 版');
  });

  it('starts over on the newest at each opening', async () => {
    getMessageVersions.mockResolvedValue(answer([version(1), version(2), version(3)]));
    await open();
    fireEvent.click(screen.getByRole('button', { name: '上一版' }));
    fireEvent.click(screen.getByRole('button', { name: '关闭' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    fireEvent.click(screen.getByRole('button', { name: '改过' }));
    await screen.findByRole('slider');
    expect(title()).toContain('第 3 版，共 3 版');
    expect(getMessageVersions).toHaveBeenCalledTimes(2);
  });

  it('says one word when almost everything is new, and shows its buttons as something that was offered', async () => {
    getMessageVersions.mockResolvedValue(answer([
      version(1, { content: { quick_replies: ['好', '再等等'] } }),
      version(2, { text: '全部推翻重来，明天再说这件事。', content: { quick_replies: ['好', '明天'] } }),
    ]));
    await open(2);
    expect(title()).toContain('重写');
    expect(page().querySelector('ins, del')).toBeNull();
    const pills = Array.from(document.querySelectorAll<HTMLElement>('[data-version-buttons] > *'));
    expect(pills.map((each) => [each.tagName, each.textContent, each.dataset.changedPiece])).toEqual([
      ['SPAN', '好', undefined], ['SPAN', '明天', 'in'], ['SPAN', '再等等', 'out'],
    ]);
  });

  it('offers to try again when the read fails, and keeps what it shows when a later one does', async () => {
    getMessageVersions.mockRejectedValueOnce(new Error('offline'));
    const view = render(mark(3));
    fireEvent.click(screen.getByRole('button', { name: '改过' }));
    const again = await screen.findByRole('button', { name: '加载失败，点击重试' });
    getMessageVersions.mockResolvedValueOnce(answer([version(1), version(2), version(3)]));
    fireEvent.click(again);
    await screen.findByRole('slider');
    getMessageVersions.mockRejectedValueOnce(new Error('offline'));
    await act(async () => view.rerender(mark(4)));
    expect(title()).toContain('第 3 版，共 3 版');
    expect(screen.queryByRole('button', { name: '加载失败，点击重试' })).toBeNull();
  });

  it('drops loaded versions on 401 or 403 refusal and lets the user retry', async () => {
    getMessageVersions.mockResolvedValueOnce(answer([version(1), version(2), version(3)]));
    const view = await open();
    expect(title()).toContain('第 3 版，共 3 版');

    getMessageVersions.mockRejectedValueOnce(new ApiError('forbidden', 403, 'forbidden'));
    await act(async () => view.rerender(mark(4)));
    const again = await screen.findByRole('button', { name: '加载失败，点击重试' });
    expect(screen.queryByRole('slider')).toBeNull();

    getMessageVersions.mockResolvedValueOnce(answer([version(1), version(2), version(3), version(4)]));
    fireEvent.click(again);
    await screen.findByRole('slider');
    expect(title()).toContain('第 4 版，共 4 版');
  });

  it('takes a sideways finger as the version beside this one, and leaves every other gesture alone', async () => {
    getMessageVersions.mockResolvedValue(answer([version(1), version(2), version(3)]));
    await open();
    const body = document.querySelector('[data-version-body]')!;
    const at = (x: number, y: number) => [{ clientX: x, clientY: y, identifier: 1 }];
    const drag = (...points: [number, number][]) => {
      const last = points[points.length - 1];
      fireEvent.touchStart(body, { touches: at(...points[0]), changedTouches: at(...points[0]) });
      for (const point of points.slice(1)) fireEvent.touchMove(body, { touches: at(...point), changedTouches: at(...point) });
      fireEvent.touchEnd(body, { touches: [], changedTouches: at(...last) });
    };
    drag([200, 200], [204, 212], [320, 214]); // Began downwards: the sheet's own drag, whatever follows.
    drag([200, 200], [212, 201], [240, 201]); // Too short.
    drag([200, 200], [212, 201], [270, 250]); // Not clearly sideways.
    expect(title()).toContain('第 3 版');
    drag([200, 200], [212, 201], [290, 205]);
    expect(title()).toContain('第 2 版');
    drag([200, 200], [188, 201], [110, 205]);
    expect(title()).toContain('第 3 版');
  });
});

describe('the mark as a target', () => {
  it('keeps clear of buttons right above it, and of the next row', () => {
    const view = render(mark(2));
    const target = () => screen.getByRole('button', { name: '改过' }).className;
    expect(target()).toContain('after:-top-[15px]');
    expect(target()).toContain('after:-bottom-[13px]');
    view.rerender(mark(2, true));
    expect(target()).toContain('after:-top-1');
    expect(target()).not.toContain('after:-top-[15px]');
  });
});
