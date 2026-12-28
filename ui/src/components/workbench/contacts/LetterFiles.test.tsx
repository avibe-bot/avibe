/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';

import '@/i18n';
import { FileViewerProvider } from '@/components/ui/file-viewer';
import { LazyImageViewerLightbox } from '@/components/ui/image-viewer';
import { parseLetterAttachments } from '@/components/workbench/letters/lettersWire';

import { LetterFiles } from './LetterFiles';

const id = (n: number) => `letter_01KDHV00000000000000000000_${n}`;
const wire = (...files: unknown[]) => parseLetterAttachments({ files }).files;
const show = (files: ReturnType<typeof wire>, veiled = false) =>
  render(<FileViewerProvider><LetterFiles files={files} veiled={veiled} /></FileViewerProvider>);
const drawn = () => [...document.querySelectorAll('[data-letter-files] img')].map((img) => img.getAttribute('src'));
const saved = () => [...document.querySelectorAll('[data-letter-files] a')].map((a) => a.getAttribute('href'));
/** The pictures the viewer has loaded: neighbours too. */
const viewed = async () => [...(await screen.findByRole('dialog')).querySelectorAll('img')].map((img) => img.getAttribute('src'));

beforeAll(async () => { await LazyImageViewerLightbox.preload(); });

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('LetterFiles', () => {
  it('draws a picture, and offers everything else only to be saved, without asking the server about it', () => {
    const asked = vi.fn();
    vi.stubGlobal('fetch', asked);
    show(wire(
      { name: '照片.jpg', size: 900, id: id(0), width: 400, height: 300 },
      ...['报价.pdf', 'page.html', 'x.svg', 'song.mp3', 'film.mp4', 'notes.md', 'list.xlsx'].map((name, n) => ({ name, size: 10, id: id(n + 1) })),
    ));
    expect(drawn()).toEqual([`/api/media/${id(0)}`]);
    expect(saved()).toEqual([...Array(8).keys()].map((n) => `/api/media/${id(n)}?download=1`));
    expect(document.querySelector('audio, video, iframe')).toBeNull();
    expect(screen.queryAllByRole('button')).toEqual([]);
    expect(asked).not.toHaveBeenCalled();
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
});
