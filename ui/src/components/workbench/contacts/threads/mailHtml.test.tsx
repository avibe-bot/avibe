/** @vitest-environment jsdom */
// Shared E13 grammar contract: reads `tests/fixtures/mail_html.json` directly (no copy)
// and verifies `readMailHtml` accepts every `shown` HTML page and refuses every `refused` page.
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { cleanup, render } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const apiFetchMock = vi.hoisted(() => vi.fn<(path: string, init?: RequestInit) => Promise<Response>>());
vi.mock('@/lib/apiFetch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/apiFetch')>()),
  apiFetch: (path: string, init?: RequestInit) => apiFetchMock(path, init),
}));

import type { LetterFile } from '../../letters/lettersWire';
import { decideLetter, parseThread } from '../../letters/threadsApi';
import { plainMailHtml, readMailHtml, readMailHtmlWithFiles } from './mailHtml';

interface MailHtmlFixtures {
  shown: { name: string; text: string; html: string | null; files?: [string, boolean][] }[];
  refused: string[];
  refused_with_files?: { files: [string, boolean][]; pages: string[] };
}

const FIXTURE_PATH = resolve(__dirname, '../../../../../../tests/fixtures/mail_html.json');
const fixtures = JSON.parse(readFileSync(FIXTURE_PATH, 'utf-8')) as MailHtmlFixtures;

const toLetterFiles = (specs?: [string, boolean][]): LetterFile[] =>
  (specs ?? []).map(([name, isPic], index) => ({
    id: `media_${index + 1}`,
    name,
    size: 1024 * (index + 1),
    ...(isPic ? { picture: { width: 640, height: 480 } } : {}),
  }));

afterEach(cleanup);

describe('mailHtml E13 reader against shared tests/fixtures/mail_html.json', () => {
  const shownHtml = fixtures.shown.filter(
    (entry): entry is { name: string; text: string; html: string; files?: [string, boolean][] } => entry.html !== null,
  );

  it('loads the shared fixture table with both shown and refused cases', () => {
    expect(shownHtml.length).toBeGreaterThan(30);
    expect(fixtures.refused.length).toBeGreaterThan(40);
  });

  it.each(shownHtml)('accepts shown case "$name" and builds React elements', ({ html, files }) => {
    const letterFiles = toLetterFiles(files);
    const elements = readMailHtml(html, letterFiles);
    expect(elements).not.toBeNull();
    const { container } = render(<div>{elements}</div>);
    // Every link of the text opens in a new tab with noopener noreferrer. A picture brings one of its own, which saves its file.
    for (const anchor of [...container.querySelectorAll('a')].filter((each) => !each.getAttribute('href')?.startsWith('/api/media/'))) {
      expect(anchor.getAttribute('target')).toBe('_blank');
      expect(anchor.getAttribute('rel')).toBe('noopener noreferrer');
    }
    // Every table is wrapped in `.vr-table-scroll` like markdown.tsx.
    for (const table of container.querySelectorAll('table')) {
      expect(table.parentElement?.className).toContain('vr-table-scroll');
    }
  });

  it.each(fixtures.refused.map((page, idx) => [idx, page] as const))('refuses invalid case #%i: %s', (_idx, page) => {
    expect(readMailHtml(page)).toBeNull();
    expect(plainMailHtml(page)).toBeNull();
  });

  it('refuses every entry in refused_with_files when present in the shared fixture table', () => {
    if (!fixtures.refused_with_files) return;
    const letterFiles = toLetterFiles(fixtures.refused_with_files.files);
    // Here the page takes more than avibe.bot: what is no picture (any more) is a name in words, below.
    for (const page of fixtures.refused_with_files.pages.filter((each) => !each.includes('"cid:2" alt="plan.pdf"'))) {
      expect(readMailHtml(page, letterFiles)).toBeNull();
      expect(plainMailHtml(page, letterFiles)).toBeNull();
    }
  });

  it('refuses oversized (>128 KiB), lone-surrogate, and depth>26 inputs', () => {
    expect(readMailHtml(`<p>${'a'.repeat(128 * 1024)}</p>`)).toBeNull();
    expect(readMailHtml('<p>\uD800</p>')).toBeNull();
    // Depth 26 (25 blockquotes + 1 p) is accepted; depth 27 is refused.
    const d26 = `${'<blockquote>'.repeat(25)}<p>ok</p>${'</blockquote>'.repeat(25)}`;
    const d27 = `${'<blockquote>'.repeat(26)}<p>no</p>${'</blockquote>'.repeat(26)}`;
    expect(readMailHtml(d26)).not.toBeNull();
    expect(readMailHtml(d27)).toBeNull();
  });

  it('extracts plain words without Markdown marks via plainMailHtml and preserves li values', () => {
    const page = '<p><strong>Friday</strong>, 3 pm:</p><ol><li value="3">third</li><li value="4">fourth</li></ol>';
    expect(plainMailHtml(page)).toBe('Friday, 3 pm: third fourth');
    const { container } = render(<div>{readMailHtml(page)}</div>);
    const items = [...container.querySelectorAll('ol > li')];
    expect(items.map((li) => li.getAttribute('value'))).toEqual(['3', '4']);
  });

  it('parses letter.html from wire JSON and sends colon-containing opaque digests back unchanged', async () => {
    const rawDigest = 'a'.repeat(64) + ':' + 'b'.repeat(64);
    const parsed = parseThread({
      id: 'l1',
      subject: 'Plan',
      partner: { bot: 'main', name: 'Vibey', address: 'vibey@home' },
      box: 'all',
      reason: null,
      deleteOn: null,
      unread: false,
      people: [{ kind: 'address', id: null, name: 'Wu', address: 'wu@acme.example', proven: true, known: null }],
      about: null,
      ours: true,
      count: 1,
      files: false,
      asks: 'l1',
      newest: { id: 'l1', at: '2026-12-30T01:00:00Z', mine: true, text: 'Friday', state: 'asks' },
      letters: [{
        id: 'l1',
        at: '2026-12-30T01:00:00Z',
        mine: true,
        who: { kind: 'address', id: null, name: 'Wu', address: 'wu@acme.example', proven: true, known: null },
        text: '**Friday**',
        html: '<p><strong>Friday</strong></p>',
        state: 'asks',
        asksWhy: 'stranger',
        first: true,
        digest: rawDigest,
        files: [],
        later: [],
        missing: [],
        more_missing: 0,
        cut: false,
      }],
    });
    expect(parsed?.letters[0].html).toBe('<p><strong>Friday</strong></p>');
    expect(parsed?.letters[0].digest).toBe(rawDigest);

    apiFetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'Content-Type': 'application/json' } }),
    );
    await decideLetter('l1', 'send', parsed!.letters[0].digest!);
    const body = JSON.parse(String(apiFetchMock.mock.calls[0][1]?.body)) as { digest: string };
    expect(body.digest).toBe(rawDigest);
  });

  it('accepts valid E17 <img src="cid:N" alt="name"> pictures from kept files and refuses every E17 violation', () => {
    const files = toLetterFiles([
      ['photo.png', true],
      ['plan.pdf', false],
      ['p (2).png', true],
      ['a&b.png', true],
    ]);

    const accepted = [
      '<p>Look:</p><p><img src="cid:1" alt="photo.png"></p>',
      '<p>Sunset <img src="cid:1" alt="photo.png"></p>',
      '<p>x <img src="cid:3" alt="p (2).png"></p>',
      '<p><img src="cid:4" alt="a&amp;b.png"></p>',
      '<ul><li><img src="cid:1" alt="photo.png"></li><li>b</li></ul>',
      '<table><thead><tr><th>a</th></tr></thead><tbody><tr><td><img src="cid:1" alt="photo.png"></td></tr></tbody></table>',
      '<blockquote><p><img src="cid:1" alt="photo.png"></p></blockquote>',
      '<h1><img src="cid:1" alt="photo.png"></h1>',
      '<p><strong><img src="cid:1" alt="photo.png"></strong></p>',
    ];
    for (const html of accepted) {
      const res = readMailHtmlWithFiles(html, files);
      expect(res).not.toBeNull();
      expect(res!.inlineFiles.size).toBe(1);
      const { container, unmount } = render(<div>{res!.content}</div>);
      const img = container.querySelector('img');
      expect(img).not.toBeNull();
      expect(img!.getAttribute('src')).toMatch(/^\/api\/media\/media_\d/);
      unmount();
    }

    const refused = [
      '<p><img src="cid:5" alt="x"></p>',
      '<p><img src="cid:0" alt="photo.png"></p>',
      '<p><img src="cid:01" alt="photo.png"></p>',
      '<p><img src="cid:1" alt="another.png"></p>',
      '<p><img src="cid:1"></p>',
      '<p><img alt="photo.png" src="cid:1"></p>',
      '<p><img src="cid:1" alt="photo.png" width="1"></p>',
      '<p><img src="cid:1" alt="photo.png" /></p>',
      "<p><img src='cid:1' alt='photo.png'></p>",
      '<p><IMG src="cid:1" alt="photo.png"></p>',
      '<p><img src="https://a.example/1.png" alt="photo.png"></p>',
      '<p><img src="data:image/png;base64,AA" alt="photo.png"></p>',
      '<p><img src="cid:1" alt="photo.png"><img src="cid:1" alt="photo.png"></p>',
      '<img src="cid:1" alt="photo.png">',
      '<table><img src="cid:1" alt="photo.png"></table>',
      '<ul><img src="cid:1" alt="photo.png"></ul>',
      '<pre><code><img src="cid:1" alt="photo.png"></code></pre>',
      '<p><code><img src="cid:1" alt="photo.png"></code></p>',
      '<p><a href="https://a.example/"><img src="cid:1" alt="photo.png"> x</a> (https://a.example/)</p>',
      '<p><img src="cid:1" alt="photo.png"></img></p>',
      '<p><img src="cid:4" alt="a&b.png"></p>',
      '<p><img src="cid:1@avibe.email" alt="photo.png"></p>',
    ];
    for (const page of refused) {
      expect(readMailHtml(page, files)).toBeNull();
    }
  });

  it('shows a file that is gone or no picture as its name, and the rest of the mail as it went out', () => {
    const files = [{ name: 'photo.png', size: 9 }, ...toLetterFiles([['plan.pdf', false]])] as LetterFile[];
    const { container } = render(
      <div>{readMailHtml('<p><strong>Look</strong> <img src="cid:1" alt="photo.png"> <img src="cid:2" alt="plan.pdf"></p>', files)}</div>,
    );
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('strong')?.textContent).toBe('Look');
    expect(container.textContent).toBe('Look photo.png plan.pdf');
  });

  it('leaves room for a long number of a list', () => {
    const { container } = render(<div>{readMailHtml('<ol><li value="1986">x</li></ol><ol><li value="2">y</li></ol>')}</div>);
    const lists = [...container.querySelectorAll('ol')];
    expect(lists.map((list) => list.getAttribute('data-ol-digits'))).toEqual(['4', null]);
    expect(lists.map((list) => list.getAttribute('style') ?? '')).toEqual([expect.stringContaining('4ch'), '']);
  });
});
