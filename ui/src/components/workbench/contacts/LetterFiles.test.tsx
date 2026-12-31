/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';
import { FileViewerProvider } from '@/components/ui/file-viewer';
import { LazyImageViewerLightbox } from '@/components/ui/image-viewer';
import { parseLetterAttachments } from '@/components/workbench/letters/lettersWire';

import { LetterFiles } from './LetterFiles';

const apiFetchMock = vi.hoisted(() => vi.fn<(path: string, init?: RequestInit) => Promise<Response>>());
vi.mock('@/lib/apiFetch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/apiFetch')>()),
  apiFetch: (path: string, init?: RequestInit) => apiFetchMock(path, init),
}));
const answers = (body: object, status = 200) => apiFetchMock.mockImplementation(async () => new Response(JSON.stringify(body), { status }));

const id = (n: number) => `letter_01KDHV00000000000000000000_${n}`;
const wire = (...files: unknown[]) => parseLetterAttachments({ files }).files;
const large = (state: string, n = 0) => ({ n, name: `大图${n}.jpg`, size: 4_200_000, state });
const show = (files: ReturnType<typeof wire>, veiled = false) =>
  render(<FileViewerProvider><LetterFiles files={files} veiled={veiled} /></FileViewerProvider>);
const drawn = () => [...document.querySelectorAll('[data-letter-files] img')].map((img) => img.getAttribute('src'));
const saved = () => [...document.querySelectorAll('[data-letter-files] a')].map((a) => a.getAttribute('href'));
/** The pictures the viewer has loaded: neighbours too. */
const viewed = async () => [...(await screen.findByRole('dialog')).querySelectorAll('img')].map((img) => img.getAttribute('src'));

beforeAll(async () => { await i18n.changeLanguage('zh'); await LazyImageViewerLightbox.preload(); });

afterEach(() => {
  cleanup();
  apiFetchMock.mockReset();
});

describe('LetterFiles', () => {
  it('draws a picture, and offers everything else only to be saved, without asking the server about it', () => {
    show(wire(
      { name: '照片.jpg', size: 900, id: id(0), width: 400, height: 300 },
      ...['报价.pdf', 'page.html', 'x.svg', 'song.mp3', 'film.mp4', 'notes.md', 'list.xlsx'].map((name, n) => ({ name, size: 10, id: id(n + 1) })),
    ));
    expect(drawn()).toEqual([`/api/media/${id(0)}`]);
    expect(saved()).toEqual([...Array(8).keys()].map((n) => `/api/media/${id(n)}?download=1`));
    expect(document.querySelector('audio, video, iframe')).toBeNull();
    expect(screen.queryAllByRole('button')).toEqual([]);
    expect(apiFetchMock).not.toHaveBeenCalled();
  });

  it('opens a drawn picture in the viewer of the chat', async () => {
    show(wire({ name: 'a.png', size: 9, id: id(0), width: 40, height: 30 }));
    fireEvent.click(document.querySelector('[data-letter-files] img')!);
    expect(await viewed()).toEqual([`/api/media/${id(0)}`]);
  });

  it('shows no picture of the junk box before he asks, and then only this one', async () => {
    show(wire({ name: 'a.png', size: 9, id: id(0), width: 40, height: 30 }, { name: 'b.png', size: 9, id: id(1), width: 40, height: 30 }), true);
    expect(drawn()).toEqual([]);
    const look = screen.getAllByRole('button');
    expect(look).toHaveLength(2);
    fireEvent.click(look[1]);
    expect(await viewed()).toEqual([`/api/media/${id(1)}`]);
  });

  it('never draws more at once than a page can hold', () => {
    show(wire(...[0, 1, 2, 3].map((n) => ({ name: `${n}.png`, size: 9, id: id(n), width: 7000, height: 7000 }))));
    expect(drawn()).toEqual([`/api/media/${id(0)}`, `/api/media/${id(1)}`]);
    expect(screen.getAllByRole('button')).toHaveLength(2);
    cleanup();
    show(wire(...[0, 1, 2].map((n) => ({ name: `${n}.jpg`, size: 9 * 1024 * 1024, id: id(n), width: 40, height: 30 }))));
    expect(drawn()).toEqual([`/api/media/${id(0)}`, `/api/media/${id(1)}`]);
  });

  it('makes an address only of an id of ours, and says a file that is gone by its name alone', () => {
    show(wire(
      { name: 'gone.pdf', size: 9 },
      ...['../../etc', 'https://evil.example/x', 'tok_abc', `${id(0)}/../x`, `${id(0)}?x=1`, 7].map((bad, n) => ({ name: `bad${n}.png`, size: 9, id: bad, width: 40, height: 30 })),
    ));
    expect(drawn()).toEqual([]);
    expect(saved()).toEqual([]);
    expect(screen.getByText('gone.pdf')).toBeTruthy();
  });

  it('brings a larger file by a tap, looks again while it is on its way, and says how long it can be had', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answers({ later: [large('coming')] });
    const again = vi.fn();
    const letter = (state: string, days = 5.5) => parseLetterAttachments({ later: [large(state)], later_until: new Date(Date.now() + days * 86_400_000).toISOString() });
    const view = (state: string, days?: number) => {
      const { files, later, laterUntil } = letter(state, days);
      return <LetterFiles files={files} later={later} until={laterUntil} letterId="01KDHV00000000000000000000" onChanged={again} />;
    };
    render(view('waits'));
    expect(screen.getByText('5 天后就取不到了。')).toBeTruthy();
    cleanup();
    render(view('waits', 0.5));
    expect(screen.getByText('不到一天就取不到了。')).toBeTruthy();
    cleanup();
    render(view('waits', -0.1));
    expect(screen.queryByText(/取不到了/)).toBeNull();
    cleanup();
    const { rerender } = render(view('waits'));
    await vi.advanceTimersByTimeAsync(7000);
    expect(again).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '取回来' }));
    expect(screen.getByRole('status').textContent).toBe('正在取…');
    await vi.waitFor(() => expect(again).toHaveBeenCalledTimes(1));
    expect(apiFetchMock.mock.calls.map(([path, init]) => [path, JSON.parse(String(init?.body))])).toEqual([
      ['/api/mail/letters/fetch', { id: '01KDHV00000000000000000000', n: '0' }]]);
    rerender(view('coming'));
    await vi.advanceTimersByTimeAsync(6500);
    expect(again.mock.calls.length).toBeGreaterThanOrEqual(3);
    rerender(view('gone'));
    const seen = again.mock.calls.length;
    await vi.advanceTimersByTimeAsync(6500);
    expect(again).toHaveBeenCalledTimes(seen);
    expect(screen.getByRole('status').textContent).toBe('已经取不到了');
    expect(screen.queryByText(/天后就取不到了/)).toBeNull();
    vi.useRealTimers();
  });

  it('says it when the wish did not arrive, and offers it again', async () => {
    answers({ error: 'later' }, 503);
    const { later } = parseLetterAttachments({ later: [large('waits'), large('waits', 1), large('nonsense', 2), { n: 'x', name: 'a' }] });
    expect(later.map((file) => file.state)).toEqual(['waits', 'waits', 'gone']);
    render(<LetterFiles files={[]} later={later} letterId="01KDHV00000000000000000000" onChanged={() => {}} />);
    fireEvent.click(screen.getAllByRole('button', { name: '取回来' })[1]);
    await screen.findByRole('alert');
    expect(screen.getAllByRole('button', { name: '取回来' })).toHaveLength(2);
  });

  it('leaves a picture he fetched where its row stood, and draws it like any other the next time', () => {
    const { later } = parseLetterAttachments({ later: [large('coming')] });
    const files = wire(
      { name: '小图.png', size: 900, id: id(0), width: 40, height: 30 },
      { name: '大图0.jpg', size: 4_200_000, id: id(1), width: 40, height: 30 },
    );
    const { rerender } = render(<LetterFiles files={files.slice(0, 1)} later={later} letterId="L" />);
    expect(screen.getByText('JPG · 4.0 MB')).toBeTruthy();
    rerender(<LetterFiles files={files} later={[]} letterId="L" />);
    expect(drawn()).toEqual([`/api/media/${id(0)}`]);
    expect(screen.getByRole('button', { name: '预览' })).toBeTruthy();
    cleanup();
    show(files);
    expect(drawn()).toEqual([`/api/media/${id(0)}`, `/api/media/${id(1)}`]);
  });

  it('says of a file why it is not fetched, and offers a press only where one helps', () => {
    const { later } = parseLetterAttachments({ later: [{ ...large('no_room', 0), need: 320 * 1024 ** 2 }, large('again', 1), large('program', 2), large('waits', 3), { ...large('gone', 4), no_room: true }] });
    render(<LetterFiles files={[]} later={later} letterId="L" />);
    const row = (state: string) => document.querySelector(`[data-large-file="${state}"]`)!;
    const why = (state: string) => row(state).querySelector('[data-large-file-why]')?.textContent;
    expect(why('no_room')).toBe('这台电脑放不下，还差 320 MB。腾出地方就自己接着取。');
    expect(why('again')).toBe('打不开了，要请对方再寄一次。');
    expect(why('program')).toBe('陌生人寄来的程序，不取。');
    expect(screen.getAllByRole('button')).toHaveLength(1);
    expect(row('waits').querySelector('button')).toBeTruthy();
    // Whoever lost it for want of room reads why, and does not look for the fault with the sender.
    expect(why('gone')).toBe('已经取不到了：这台电脑放不下。');
    cleanup();
    render(<LetterFiles files={[]} later={parseLetterAttachments({ later: [large('a word of a later version')] }).later} letterId="L" />);
    expect(why('gone')).toBe('已经取不到了');
    expect(screen.queryByRole('button')).toBeNull();
    cleanup();
    // It goes on by itself, but not for ever: he has to make room before that day.
    const until = new Date(Date.now() + 5.5 * 86_400_000).toISOString();
    render(<LetterFiles files={[]} later={parseLetterAttachments({ later: [large('no_room')] }).later} until={until} letterId="L" />);
    expect(screen.getByText('5 天后就取不到了。')).toBeTruthy();
  });

  it('says how far a large file is, and never that all of it is here before it stands there', () => {
    const at = (here?: number) => parseLetterAttachments({ later: [{ ...large('coming'), ...(here === undefined ? {} : { here }) }] }).later;
    const { size } = large('coming');
    const { rerender } = render(<LetterFiles files={[]} later={at()} letterId="L" />);
    const said = () => screen.getByRole('status').textContent;
    expect(said()).toBe('正在取…');
    for (const [here, words] of [[0, '正在取…'], [Math.floor(size / 2), '正在取，50%'], [size, '正在取，99%']] as const) {
      rerender(<LetterFiles files={[]} later={at(here)} letterId="L" />);
      expect(said()).toBe(words);
    }
  });

  it('says that it stopped where nothing moves, until when it can be had, and no longer looks every few seconds', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { size } = large('coming');
    const again = vi.fn();
    const view = (rests: boolean) => {
      const { later, laterUntil } = parseLetterAttachments({ later: [{ ...large('coming'), here: Math.floor(size * 0.625), rests }], later_until: new Date(Date.now() + 5.5 * 86_400_000).toISOString() });
      return <LetterFiles files={[]} later={later} until={laterUntil} letterId="L" onChanged={again} />;
    };
    const { rerender } = render(view(true));
    expect(screen.getByRole('status').textContent).toBe('停在 62%，过后自己接着取。');
    expect(screen.getByText('5 天后就取不到了。')).toBeTruthy();
    await vi.advanceTimersByTimeAsync(6500);
    expect(again).not.toHaveBeenCalled();
    rerender(view(false));
    expect(screen.getByRole('status').textContent).toBe('正在取，62%');
    await vi.advanceTimersByTimeAsync(3500);
    expect(again).toHaveBeenCalled();
    vi.useRealTimers();
  });
});
