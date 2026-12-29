import { expect, test, type Page } from '../support/browserTest';

// Very large or deeply nested Markdown is shown as plain text.

const transcript = (page: Page) => page.getByTestId('chat-transcript');

function makeRow(index: number, id: string, author: 'user' | 'agent', text: string) {
  const at = new Date(Date.UTC(2026, 9, 1, 8, 0) + index * 60_000).toISOString();
  return {
    id,
    scope_id: 'avibe::project::proj_avibe',
    platform: 'avibe',
    author,
    type: author === 'user' ? 'user' : 'result',
    source: author,
    author_id: author === 'user' ? 'local' : null,
    author_name: null,
    native_message_id: null,
    content_text: text,
    content_json: '{}',
    metadata_json: '{}',
    created_at: at,
    updated_at: at,
    delivered_at: at,
    read_at: at,
  };
}

test('very large or deeply nested Markdown is shown as plain text and keeps the chat scrollable', async ({ page, browserName }, testInfo) => {
  const largeTable = `${'|a'.repeat(1_000)}|\n${'|-'.repeat(1_000)}|\n${'|\n'.repeat(2_000)}table-tail`;
  const deepQuotes = `${'>'.repeat(32_000)} quote-tail`;
  const deepLists = `${'- '.repeat(16_000)}list-tail`;

  const rows = [
    makeRow(0, 'msg_intro', 'user', 'Opening note'),
    makeRow(1, 'msg_reply_1', 'agent', 'Normal **Markdown** reply:\n\n- first item\n- second item'),
    makeRow(2, 'msg_large_table', 'agent', largeTable),
    makeRow(3, 'msg_mid', 'user', 'Next question'),
    makeRow(4, 'msg_deep_quotes', 'agent', deepQuotes),
    makeRow(5, 'msg_deep_lists', 'agent', deepLists),
    makeRow(6, 'msg_tail', 'agent', 'Final reply with `code` and a [link](https://example.com).'),
  ];

  await page.route('**/api/**', (route) => route.fulfill({ status: 503, json: { error: 'No backend in this fixture' } }));
  await page.addInitScript((seeded) => {
    (window as unknown as { __realRows?: unknown }).__realRows = seeded;
  }, rows);

  const openStart = Date.now();
  await page.goto('/e2e/chat-scroll/fixture.html?images=0&delay=0');
  await expect(transcript(page).locator('[data-message-id="msg_tail"]')).toBeVisible();
  const openMs = Date.now() - openStart;

  const plainCheck = await page.evaluate(() => {
    const read = (id: string) => {
      const row = document.querySelector(`[data-message-id="${id}"]`);
      const plain = row?.querySelector('.vr-markdown-plain');
      return {
        hasPlain: plain !== null,
        length: plain?.textContent?.length ?? 0,
        tail: plain?.textContent?.slice(-12) ?? '',
        hasMarkdownBlock: row?.querySelector('.vr-markdown table, .vr-markdown blockquote, .vr-markdown ul') !== null,
      };
    };
    const normalRow = document.querySelector('[data-message-id="msg_reply_1"]');
    return {
      table: read('msg_large_table'),
      quotes: read('msg_deep_quotes'),
      lists: read('msg_deep_lists'),
      normalHasList: normalRow?.querySelector('.vr-markdown ul li') !== null,
    };
  });

  expect(plainCheck.table).toEqual({
    hasPlain: true,
    length: largeTable.length,
    tail: largeTable.slice(-12),
    hasMarkdownBlock: false,
  });
  expect(plainCheck.quotes).toEqual({
    hasPlain: true,
    length: deepQuotes.length,
    tail: deepQuotes.slice(-12),
    hasMarkdownBlock: false,
  });
  expect(plainCheck.lists).toEqual({
    hasPlain: true,
    length: deepLists.length,
    tail: deepLists.slice(-12),
    hasMarkdownBlock: false,
  });
  expect(plainCheck.normalHasList).toBe(true);

  const selectedText = await page.evaluate(() => {
    const plain = document.querySelector('[data-message-id="msg_deep_lists"] .vr-markdown-plain');
    if (!plain?.firstChild) return '';
    const range = document.createRange();
    const len = plain.textContent?.length ?? 0;
    range.setStart(plain.firstChild, Math.max(0, len - 9));
    range.setEnd(plain.firstChild, len);
    const sel = window.getSelection();
    sel?.removeAllRanges();
    sel?.addRange(range);
    const text = sel?.toString() ?? '';
    sel?.removeAllRanges();
    return text;
  });
  expect(selectedText).toBe('list-tail');

  const scrollStart = Date.now();
  const initialTop = await transcript(page).evaluate((el) => el.scrollTop);
  const box = (await transcript(page).boundingBox())!;
  if (browserName === 'chromium') {
    const cdp = await page.context().newCDPSession(page);
    await cdp.send('Input.synthesizeScrollGesture', {
      x: Math.round(box.x + box.width / 2),
      y: Math.round(box.y + box.height * 0.3),
      yDistance: 900,
      speed: 4000,
      gestureSourceType: 'touch',
      preventFling: false,
    });
    await cdp.detach();
  } else {
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    for (let step = 0; step < 10; step += 1) {
      await page.mouse.wheel(0, -90);
      await page.waitForTimeout(16);
    }
  }
  await expect.poll(() => transcript(page).evaluate((el) => el.scrollTop)).toBeLessThan(initialTop);

  const scrollMetrics = await page.evaluate(async () => {
    const el = document.querySelector('[data-testid="chat-transcript"]') as HTMLElement | null;
    if (!el) return null;
    const raf = () => new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
    const maxScroll = Math.max(0, el.scrollHeight - el.clientHeight);
    window.__scrollLab.reader();
    el.scrollTop = 0;
    await raf();
    await raf();
    const topPos = el.scrollTop;
    window.__scrollLab.reader();
    el.scrollTop = Math.floor(maxScroll / 2);
    await raf();
    await raf();
    const midPos = el.scrollTop;
    window.__scrollLab.reader();
    el.scrollTop = maxScroll;
    await raf();
    await raf();
    const endPos = el.scrollTop;
    return { maxScroll, topPos, midPos, endPos };
  });
  const scrollMs = Date.now() - scrollStart;

  expect(scrollMetrics).not.toBeNull();
  expect(scrollMetrics!.maxScroll).toBeGreaterThan(0);
  expect(scrollMetrics!.topPos).toBe(0);
  expect(scrollMetrics!.endPos).toBeGreaterThan(scrollMetrics!.midPos);

  console.log(`PLAIN_MARKDOWN_TIMING project=${testInfo.project.name} openMs=${openMs} scrollMs=${scrollMs}`);
});
