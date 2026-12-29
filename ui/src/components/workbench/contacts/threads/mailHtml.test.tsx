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

import { decideLetter, parseThread } from '../../letters/threadsApi';
import { plainMailHtml, readMailHtml } from './mailHtml';

interface MailHtmlFixtures {
  shown: { name: string; text: string; html: string | null }[];
  refused: string[];
}

const FIXTURE_PATH = resolve(__dirname, '../../../../../../tests/fixtures/mail_html.json');
const fixtures = JSON.parse(readFileSync(FIXTURE_PATH, 'utf-8')) as MailHtmlFixtures;

afterEach(cleanup);

describe('mailHtml E13 reader against shared tests/fixtures/mail_html.json', () => {
  const shownHtml = fixtures.shown.filter((entry): entry is { name: string; text: string; html: string } => entry.html !== null);

  it('loads the shared fixture table with both shown and refused cases', () => {
    expect(shownHtml.length).toBeGreaterThan(30);
    expect(fixtures.refused.length).toBeGreaterThan(40);
  });

  it.each(shownHtml)('accepts shown case "$name" and builds React elements', ({ html }) => {
    const elements = readMailHtml(html);
    expect(elements).not.toBeNull();
    const { container } = render(<div>{elements}</div>);
    // Every link opens in a new tab with noopener noreferrer.
    for (const anchor of container.querySelectorAll('a')) {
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
});
