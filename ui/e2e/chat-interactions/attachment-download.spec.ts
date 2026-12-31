import { createServer, request, type ServerResponse } from 'node:http';
import { mkdir, readFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { expect, test, type Page } from '../support/browserTest';

const firstChunk = Buffer.alloc(64 * 1024, 0x41);
const otherChunks = Buffer.alloc(3 * firstChunk.length, 0x42);
const bytes = firstChunk.length + otherChunks.length;
const fixture = '/e2e/chat-interactions/fixture.html?downloads';

// Playwright route.fulfill buffers the whole response; this server holds actual
// HTTP body chunks across browser assertions, forwarding only UI asset reads.
async function attachmentServer(vite: string) {
  const pending = new Map<string, ServerResponse[]>();
  const server = createServer((req, res) => {
    const url = new URL(req.url!, vite);
    if (url.pathname === '/status') {
      res.writeHead(200, { 'Content-Type': 'application/json' }).end('{"state":"running"}');
      return;
    }
    const match = /^\/api\/media\/(known|unknown|large|image)(\/meta)?$/.exec(url.pathname);
    if (match) {
      const [, name, meta] = match;
      if (name === 'image' && !url.searchParams.has('download')) {
        res.setHeader('Content-Type', 'image/png');
        res.end(Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jD1sAAAAASUVORK5CYII=', 'base64'));
      } else if (meta) {
        res.setHeader('Content-Type', 'application/json');
        res.end(JSON.stringify({ name: `${name}.zip`, ext: 'zip', size: name === 'large' ? 32 * 1024 * 1024 : name === 'unknown' ? null : bytes }));
      } else {
        const key = name + (url.searchParams.has('download') ? ':anchor' : '');
        const list = pending.get(key) ?? [];
        list.push(res);
        pending.set(key, list);
        if (['large', 'image'].includes(name)) {
          res.writeHead(200, {
            'Content-Type': 'application/octet-stream',
            'Content-Disposition': `attachment; filename="${name}.bin"`,
          });
          res.end(firstChunk);
        }
      }
      return;
    }
    if (url.pathname.startsWith('/api/')) {
      res.writeHead(200, { 'Content-Type': 'application/json' }).end('{}');
      return;
    }
    // Match the instance's fallback to index.html for a deep link.
    if (url.pathname.startsWith('/chat/') && req.headers['sec-fetch-dest'] === 'document') url.pathname = '/';
    const upstream = request(url, (reply) => {
      res.writeHead(reply.statusCode!, reply.headers);
      reply.pipe(res);
    });
    upstream.on('error', () => res.destroy());
    upstream.end();
  });
  await new Promise<void>((done) => server.listen(0, '127.0.0.1', done));
  const address = server.address();
  if (!address || typeof address === 'string') throw new Error('Missing test server address');
  return {
    url: `http://127.0.0.1:${address.port}`,
    pending,
    chunk(res: ServerResponse, known: boolean) {
      res.writeHead(200, {
        'Content-Type': 'application/zip',
        'Content-Disposition': "attachment; filename*=UTF-8''server.zip",
        ...(known ? { 'Content-Length': bytes } : {}),
      });
      res.write(firstChunk);
    },
    stop() { server.closeAllConnections(); server.close(); },
  };
}

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('i18nextLng', new URLSearchParams(location.search).get('lang') ?? 'en'));
});

async function serveRoutedChats(page: Page) {
  const first = 'download-first';
  const second = 'download-second';
  const title = 'Second conversation';
  let releaseSecond!: () => void;
  const held = new Promise<void>((resolve) => { releaseSecond = resolve; });
  const now = '2026-12-07T00:00:00Z';
  const turnState = {
    in_flight: false, foreground: 'idle', native_turn_started: false, pending_input_count: 0,
    background_activities: [], pending_activity_output_count: 0, connection: 'connected',
  };
  await page.route('**/api/workbench/projects-bootstrap**', (route) => route.fulfill({ json: { projects: [], sessions: {} } }));
  await page.route('**/api/topic-list**', (route) => route.fulfill({
    json: { projects: [], root: { rows: [], total: 0, next: null, unread: 0 }, open: {}, unread_projects: {} },
  }));
  await page.route('**/api/projects**', (route) => route.fulfill({ json: { projects: [], sessions: {} } }));
  await page.route('**/api/inbox?**', (route) => route.fulfill({ json: { sessions: [], unread: {} } }));
  await page.route('**/api/sessions/*/turn-state', (route) => route.fulfill({ json: turnState }));
  await page.route('**/api/sessions/*/queue', (route) => route.fulfill({ json: { queued: [] } }));
  await page.route('**/api/sessions/*/activity**', (route) => route.fulfill({ json: { groups: [] } }));
  await page.route('**/api/session', (route) => route.fulfill({ json: {
    remote: false, authenticated: true, authorization_state: 'current',
    instance_kind: 'personal', instance_role: 'owner', author_id: 'local',
  } }));
  await page.route('**/api/config', (route) => route.fulfill({ json: {
    version: 'v2', mode: 'local', setup_completed: true, setup_state: { needs_setup: false }, language: 'en',
  } }));
  await page.route('**/api/sessions/*/bootstrap', async (route) => {
    const id = new URL(route.request().url()).pathname.split('/')[3];
    if (id === second) await held;
    await route.fulfill({ json: {
      session: {
        id, scope_id: null, title: id === second ? title : 'First conversation', status: 'active', agent_status: 'idle',
        agent_name: 'codex', agent_backend: 'codex', metadata: {}, created_at: now, updated_at: now,
      },
      messages: id === first ? [{
        id: 'download-message', session_id: id, author: 'agent', type: 'result', source: 'agent',
        text: `[known.zip](/api/media/known)\n\n[Open second chat](/chat/${second})`,
        content: {}, metadata: {}, created_at: now, updated_at: now,
      }] : [],
      agents: [{ name: 'codex', backend: 'codex', enabled: true }], default_agent_name: 'codex',
      capabilities: { can_chat: true }, config: { ui: {} }, queued: [], next_after_id: null, next_before_id: null,
      draft: { text: '', updated_at: null },
      turn_state: turnState,
    } });
  });
  return { first, second, title, releaseSecond };
}

for (const native of [false, true]) {
  test(`Workbench retains a ${native ? 'native attempt' : 'streamed attachment'} through a cold chat switch`, async ({ page, baseURL }, testInfo) => {
    test.skip(testInfo.project.name !== 'desktop', 'Real Workbench route and desktop transfer');
    const http = await attachmentServer(baseURL!);
    const chats = await serveRoutedChats(page);
    try {
      await page.emulateMedia({ reducedMotion: 'reduce' });
      await page.route('**/*', (route) => new URL(route.request().url()).origin === http.url
        ? route.fallback() : route.abort());
      if (native) {
        await page.addInitScript(() => {
          Object.defineProperty(window, '__AVIBE_ATTACHMENT_PROGRESS__', { value: 1 });
          document.addEventListener('click', (event) => {
            if (!(event.target instanceof HTMLAnchorElement)) return;
            const id = new URL(event.target.href).searchParams.get('avibe_attempt');
            if (id) {
              document.body.dataset.attempt = id;
              event.preventDefault();
            }
          });
          document.addEventListener('avibe:test-attachment-finished', () => {
            const id = document.body.dataset.attempt!;
            // Apply the same delivery eligibility check as the native event script.
            if (window.__avibeOwnsAttachmentAttempt?.(id)) {
              window.dispatchEvent(new CustomEvent('avibe:attachment-progress', {
                detail: { id, kind: 'saved', location: 'Fixture folder' },
              }));
            }
          });
        });
      }
      await page.goto(`${http.url}/chat/${chats.first}`);
      await expect(page.getByText('ZIP · 256 KB')).toBeVisible();
      await page.locator('a[download][href*="/known"]').click();
      if (native) {
        await expect(page.locator('body')).toHaveAttribute('data-attempt', /^[a-f0-9]{32}$/);
      } else {
        await expect.poll(() => http.pending.get('known')?.length).toBe(1);
        http.chunk(http.pending.get('known')![0], true);
        await expect(page.getByRole('progressbar', { name: 'Download progress' })).toHaveAttribute('aria-valuenow', '25');
      }

      await page.getByRole('link', { name: 'Open second chat' }).click();
      await expect(page).toHaveURL(`${http.url}/chat/${chats.second}`);
      await expect(page.locator('[data-chat-skeleton="page"]')).toBeVisible();
      await expect(page.getByText('Downloading', { exact: true })).toBeVisible();

      if (native) {
        await page.evaluate(() => document.dispatchEvent(new Event('avibe:test-attachment-finished')));
        await expect(page.getByText('Fixture folder')).toBeVisible();
      } else {
        await expect(page.getByRole('progressbar', { name: 'Download progress' })).toHaveAttribute('aria-valuenow', '25');
        await capture(page, 'cold-chat-switch-progress.png');
        const downloaded = page.waitForEvent('download', { timeout: 5_000 });
        http.pending.get('known')![0].end(otherChunks);
        const transfer = await downloaded;
        expect(transfer.suggestedFilename()).toBe('server.zip');
        expect((await readFile((await transfer.path())!)).equals(Buffer.concat([firstChunk, otherChunks]))).toBe(true);
        expect(http.pending.get('known')).toHaveLength(1);
        expect(http.pending.has('known:anchor')).toBe(false);
        await expect(page.getByText('Handed off to the browser')).toBeVisible();
      }

      chats.releaseSecond();
      await expect(page.getByText(chats.title, { exact: true }).first()).toBeVisible();
      await expect(page.getByText(native ? 'Fixture folder' : 'Handed off to the browser')).toBeVisible();
    } finally {
      chats.releaseSecond();
      http.stop();
    }
  });
}

test('FileCard shows only received bytes, retries the same file, and stays above a growing composer', async ({ page, baseURL, browserName }) => {
  test.skip(browserName !== 'chromium' || (await page.evaluate(() => navigator.userAgent)).includes('iPhone'), 'Desktop stream path');
  const http = await attachmentServer(baseURL!);
  try {
    await page.goto(http.url + fixture);
    await expect(page.getByText('ZIP · 256 KB')).toHaveCount(1);
    const card = page.locator('a[download][href*="/known"]');
    const bar = page.getByRole('progressbar', { name: 'Download progress' });
    const toast = page.getByText('Downloading', { exact: true });
    await page.evaluate(() => {
      document.addEventListener('click', () => requestAnimationFrame(() => {
        document.body.dataset.feedbackByFrame = String(document.body.innerText.includes('Downloading'));
      }), { once: true });
    });
    await card.click();
    await expect(page.locator('body')).toHaveAttribute('data-feedback-by-frame', 'true');
    await expect(bar).toHaveCount(0);
    await card.click();
    await expect.poll(() => http.pending.get('known')?.length).toBe(1);
    const first = http.pending.get('known')![0];
    http.chunk(first, true);
    await expect(bar).toHaveAttribute('aria-valuenow', '25');
    await expect(page.getByText('64 KB / 256 KB', { exact: true })).toBeVisible();
    const wrapper = page.locator('[data-fixture-composer]');
    const before = (await wrapper.boundingBox())!;
    const toastBefore = (await toast.boundingBox())!;
    const editor = wrapper.getByRole('textbox');
    await editor.fill('one\ntwo\nthree\nfour\nfive\nsix\nseven\neight');
    await expect.poll(async () => (await wrapper.boundingBox())!.y).toBeLessThan(before.y);
    expect((await toast.boundingBox())!.y).toBeLessThan(toastBefore.y);
    await capture(page, 'wide-real-progress.png');
    first.destroy();
    const retry = page.getByRole('button', { name: 'Retry', exact: true });
    await expect(retry).toBeVisible();
    const button = (await retry.boundingBox())!;
    expect(button.width).toBeLessThan(120);
    await retry.click();
    await expect.poll(() => http.pending.get('known')?.length).toBe(2);
    const downloaded = page.waitForEvent('download');
    http.chunk(http.pending.get('known')![1], true);
    http.pending.get('known')![1].end(otherChunks);
    expect((await downloaded).suggestedFilename()).toBe('server.zip');
    await expect(page.getByText('Handed off to the browser')).toBeVisible();
    await expect(page.getByText('Download complete')).toHaveCount(0);
    await expect(page.getByText(/Saved to Downloads/)).toHaveCount(0);
  } finally {
    http.stop();
  }
});

test('large files and old shells hand off once; the image keeps its old path', async ({ page, baseURL, browserName }, testInfo) => {
  test.skip(browserName !== 'chromium', 'Chromium download evidence');
  const http = await attachmentServer(baseURL!);
  try {
    // Desktop exercises the ordinary browser handoff; the touch project
    // exercises the same behavior on an older native desktop shell.
    if (testInfo.project.name === 'chromium-touch') {
      await page.addInitScript(() => {
        Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { value: true });
      });
    }
    await page.goto(http.url + fixture);
    await expect(page.getByText('ZIP · 32 MB')).toBeVisible();
    const done = page.waitForEvent('download');
    await page.locator('a[download][href*="/large"]').click();
    expect((await done).suggestedFilename()).toBe('large.bin');
    await expect(page.getByText('Handed off to the browser')).toBeVisible();
    await expect(page.getByRole('progressbar')).toHaveCount(0);
    await expect(page.getByText('Download complete')).toHaveCount(0);
    expect(http.pending.get('large:anchor')).toHaveLength(1);
    expect(http.pending.has('large')).toBe(false);
    await page.getByRole('button', { name: 'Close' }).click();
    const image = page.waitForEvent('download');
    await page.locator('a[download][href*="/image"]').click({ force: true });
    expect((await image).suggestedFilename()).toBe('image.bin');
    await expect(page.getByText('Handed off to the browser')).toHaveCount(0);
  } finally {
    http.stop();
  }
});

test('installed-iOS branch retains a completed File for a fresh tap and never follows the file URL', async ({ page, baseURL, browserName }) => {
  test.skip(browserName !== 'webkit', 'WebKit touch project; share API effects stubbed');
  const http = await attachmentServer(baseURL!);
  try {
    await page.addInitScript(() => {
      Object.defineProperty(navigator, 'standalone', { value: true });
      Object.defineProperty(navigator, 'canShare', { value: () => true });
      Object.defineProperty(navigator, 'share', { value: ({ files }: ShareData) => {
        const file = files?.[0];
        if (document.body.dataset.activate !== 'true') return Promise.reject(new DOMException('Activation expired', 'NotAllowedError'));
        document.body.dataset.file = `${file?.name}:${file?.size}`;
        return Promise.reject(new DOMException('Dismissed', 'AbortError'));
      } });
    });
    await page.goto(http.url + fixture);
    await page.locator('a[download][href*="/unknown"]').click();
    await expect.poll(() => http.pending.get('unknown')?.length).toBe(1);
    const media = http.pending.get('unknown')![0];
    http.chunk(media, false);
    // WebKit may hold back the end of a piece until the next one comes: what it has given is what is shown.
    await expect(page.getByText(/^(?:[1-9]\d+|\d\.\d) KB downloaded · Total size unknown$/)).toBeVisible();
    await expect(page.getByRole('progressbar')).toHaveCount(0);
    await capture(page, 'phone-real-unknown.png');
    media.end(otherChunks);
    const action = page.getByRole('button', { name: 'Open share sheet' });
    await expect(action).toBeVisible();
    await page.locator('body').evaluate((node) => { node.dataset.activate = 'true'; });
    await action.click();
    await expect(page.locator('body')).toHaveAttribute('data-file', 'server.zip:262144');
    await expect(page.getByText('Cancelled', { exact: true })).toBeVisible();
    expect(http.pending.get('unknown')).toHaveLength(1);
    expect(http.pending.has('unknown:anchor')).toBe(false);
    expect(page.url()).toBe(http.url + fixture);
  } finally {
    http.stop();
  }
});

test('native events are isolated to the current attempt; phone Retry is full-width with no divider', async ({ page, baseURL, browserName }) => {
  test.skip(browserName !== 'webkit', 'Phone layout and synthetic native bridge boundary');
  const http = await attachmentServer(baseURL!);
  try {
    await page.addInitScript(() => {
      Object.defineProperty(window, '__AVIBE_ATTACHMENT_PROGRESS__', { value: 1 });
      document.addEventListener('click', (e) => {
        const target = e.target;
        if (!(target instanceof HTMLAnchorElement)) return;
        const url = new URL(target.href);
        const id = url.searchParams.get('avibe_attempt');
        if (!id) return;
        document.body.dataset[url.pathname.split('/').pop()!] = id;
        e.preventDefault();
      });
    });
    await page.goto(http.url + fixture);
    const card = page.locator('a[download][href*="/known"]');
    await card.click();
    await page.locator('a[download][href*="/unknown"]').click();
    const id = (await page.locator('body').getAttribute('data-known'))!;
    const other = (await page.locator('body').getAttribute('data-unknown'))!;
    expect(id).not.toEqual(other);
    const send = (detail: Record<string, string | number>) => page.evaluate((d) => {
      window.dispatchEvent(new CustomEvent('avibe:attachment-progress', { detail: d }));
    }, detail);
    await send({ id, kind: 'failed', reason: 'connection' });
    await send({ id: other, kind: 'exportReady' });
    await expect(page.getByText('Ready to export')).toBeVisible();
    await expect(page.getByText('Download complete')).toHaveCount(0);
    await page.getByRole('button', { name: 'Close' }).last().click();
    const retry = page.getByRole('button', { name: 'Retry' });
    const geometry = await retry.evaluate((el) => {
      const row = el.parentElement!;
      return {
        button: el.getBoundingClientRect().width,
        card: row.parentElement!.getBoundingClientRect().width,
        divider: getComputedStyle(row).borderTopWidth,
      };
    });
    expect(geometry.button).toBeGreaterThan(geometry.card - 30);
    expect(geometry.divider).toBe('0px');
    await capture(page, 'phone-retry.png');
    await retry.click();
    const freshId = (await page.locator('body').getAttribute('data-known'))!;
    expect(freshId).not.toEqual(id);
    await send({ id, kind: 'saved', location: 'old-path' });
    await expect(page.getByText('old-path')).toHaveCount(0);
    await send({ id: freshId, kind: 'saved' });
    await expect(page.getByText('Download complete')).toBeVisible();
    await expect(page.getByText('Saved to Downloads')).toHaveCount(0);
    await send({ id: freshId, kind: 'progress', received: 65536, total: 262144 });
    await expect(page.getByRole('progressbar')).toHaveCount(0);
    await page.reload();
    await expect(card).toBeVisible();
    await send({ id: freshId, kind: 'saved', location: 'previous-document-path' });
    await expect(page.getByText('Download complete')).toHaveCount(0);
    await expect(page.getByText('previous-document-path')).toHaveCount(0);
  } finally {
    http.stop();
  }
});

test('desktop completion uses concise localized locations and only exposes receipted actions', async ({ page, baseURL }, testInfo) => {
  test.skip(testInfo.project.name !== 'desktop', 'Wide desktop and responsive resize');
  const http = await attachmentServer(baseURL!);
  const receipt = '1234567890abcdef1234567890abcdef';
  try {
    await page.addInitScript(() => {
      const config = new URLSearchParams(location.search);
      Object.defineProperty(window, '__AVIBE_ATTACHMENT_PROGRESS__', { value: 1 });
      if (config.has('desktop')) Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { value: true });
      if (config.has('actions')) Object.defineProperty(window, '__AVIBE_ATTACHMENT_ACTIONS__', { value: 1 });
      if (config.has('ios')) Object.defineProperty(window, 'avibeNative', {
        value: { contract: 1, platform: 'ios', capabilities: {}, call: () => null, on: () => () => {} },
      });
      document.addEventListener('click', (event) => {
        const link = event.target instanceof Element ? event.target.closest('a[href]') : null;
        if (!(link instanceof HTMLAnchorElement)) return;
        const url = new URL(link.href);
        const id = url.searchParams.get('avibe_attempt');
        if (id) {
          document.body.dataset.attempt = id;
          event.preventDefault();
        } else if (url.host === 'attachment-action' && !event.defaultPrevented) {
          event.preventDefault();
          document.body.dataset.action = link.href;
          window.dispatchEvent(new CustomEvent('avibe:attachment-action-result', {
            detail: { id: url.pathname.split('/').at(-1), ok: false },
          }));
        }
      });
    });
    const complete = async (flags: string, fields: Record<string, unknown>) => {
      await page.goto(`${http.url}${fixture}&${flags}`);
      await page.locator('a[download][href*="/known"]').click();
      await expect(page.locator('body')).toHaveAttribute('data-attempt', /^[a-f0-9]{32}$/);
      await page.evaluate((fields) => window.dispatchEvent(new CustomEvent('avibe:attachment-progress', {
        detail: { id: document.body.dataset.attempt, kind: 'saved', ...fields },
      })), fields);
    };
    const links = page.locator('a[href^="avibe-app://attachment-action/"]');
    const mac = { id: receipt, platform: 'macos', open: true };
    for (const flags of ['desktop&legacy', 'actions', 'desktop&actions&ios']) {
      await complete(flags, { inDownloads: true, actions: mac });
      await expect(page.getByText('Download complete')).toBeVisible();
      await expect(links).toHaveCount(0);
      await expect(page.getByText(/Finder|访达/)).toHaveCount(0);
    }
    await complete('desktop&actions', { inDownloads: true });
    await expect(page.getByText('Saved to Downloads').filter({ visible: true })).toBeVisible();
    await expect(links).toHaveCount(0);
    await complete('desktop&actions', { inDownloads: true, actions: mac });
    const finder = page.getByRole('link', { name: 'Show in Finder' });
    await expect(links).toHaveCount(1); // Old native still advertises `open: true`.
    await expect(page.getByRole('link', { name: 'Open', exact: true })).toHaveCount(0);
    expect((await finder.boundingBox())!.height).toBe(24);
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(links).toHaveCount(0);
    await expect(page.getByText('Saved to Downloads')).toBeVisible();
    await page.setViewportSize({ width: 1280, height: 720 });
    await expect(finder).toBeVisible();
    await finder.evaluate((node: HTMLAnchorElement) => node.click());
    await expect(page.locator('body')).not.toHaveAttribute('data-action', /.+/);
    await finder.focus();
    await page.keyboard.press('Enter');
    await expect(page.locator('body')).toHaveAttribute('data-action', `avibe-app://attachment-action/reveal/${receipt}`);
    await expect(page.getByText('File action unavailable.')).toBeVisible();
    await expect(page.getByText('Download complete')).toBeVisible();
    await expect(links).toHaveCount(0);

    const windows = { id: receipt, platform: 'windows' };
    await complete('desktop&actions', { inDownloads: true, actions: windows });
    await expect(page.getByText('Saved to Downloads').filter({ visible: true })).toBeVisible();
    await expect(page.getByRole('link', { name: 'Show in folder' })).toBeVisible();
    await expect(links).toHaveCount(1);
    await complete('desktop&actions', { directory: '评审材料', location: '评审材料', actions: windows });
    await expect(page.getByText('Saved to “评审材料”').filter({ visible: true })).toBeVisible();
    await complete('desktop&actions', { directory: 'Downloads', location: 'Downloads', actions: windows });
    await expect(page.getByText('Saved to “Downloads”').filter({ visible: true })).toBeVisible();
    await expect(page.getByText('Saved to Downloads')).toHaveCount(0);
    await complete('desktop&actions', { directory: null, actions: windows });
    await expect(page.getByText('Download complete')).toBeVisible();
    await expect(page.getByText(/Saved to/)).toHaveCount(0);
    await complete('desktop&actions&lang=zh', { directory: '评审材料', actions: windows });
    await expect(page.getByText('已保存到“评审材料”').filter({ visible: true })).toBeVisible();
    await expect(page.getByRole('link', { name: '在文件夹中显示' })).toBeVisible();
    await complete('desktop&actions&lang=zh', { inDownloads: true, actions: mac });
    await expect(page.getByRole('link', { name: '在访达中显示' })).toBeVisible();
    await expect(page.getByRole('link', { name: '打开', exact: true })).toHaveCount(0);
    await expect(page.getByText(/Finder/)).toHaveCount(0);
  } finally {
    http.stop();
  }
});

test('an actionable completion counts only unhovered and unfocused time, including on resize', async ({ page, baseURL }, testInfo) => {
  test.skip(testInfo.project.name !== 'desktop', 'Wide desktop and responsive resize');
  const http = await attachmentServer(baseURL!);
  try {
    await page.clock.install();
    await page.addInitScript(() => {
      for (const [key, value] of Object.entries({
        __AVIBE_ATTACHMENT_PROGRESS__: 1, __AVIBE_ATTACHMENT_ACTIONS__: 1, __AVIBE_DESKTOP_SHELL__: true,
      })) Object.defineProperty(window, key, { value });
      document.addEventListener('click', (event) => {
        const link = event.target instanceof HTMLAnchorElement ? event.target : null;
        const id = link && new URL(link.href).searchParams.get('avibe_attempt');
        if (id) {
          event.preventDefault();
          window.dispatchEvent(new CustomEvent('avibe:attachment-progress', {
            detail: { id, kind: 'saved', inDownloads: true, actions: {
              id: 'abcdef1234567890abcdef1234567890', platform: 'macos',
            } },
          }));
        }
      });
    });
    await page.goto(http.url + fixture);
    const card = page.locator('a[download][href*="/known"]');
    const complete = page.getByText('Download complete');
    const reveal = page.getByRole('link', { name: 'Show in Finder' });
    await card.click();
    await expect(complete).toBeVisible();
    await page.clock.runFor(10_000);
    await reveal.hover();
    await reveal.focus();
    await page.mouse.move(0, 0);
    await page.clock.runFor(15_000);
    await expect(complete).toBeVisible();
    await reveal.hover();
    await reveal.press('Tab');
    await expect(reveal).not.toBeFocused();
    await page.clock.runFor(15_000);
    await expect(complete).toBeVisible();
    await page.mouse.move(0, 0);
    await page.clock.runFor(3_500);
    await expect(complete).toBeVisible();
    await page.clock.runFor(500);
    await expect(complete).toHaveCount(0);

    await card.click();
    await reveal.hover();
    await reveal.focus();
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(page.locator('a[href^="avibe-app://attachment-action/"]')).toHaveCount(0);
    await page.clock.runFor(6_100);
    await expect(complete).toHaveCount(0);
  } finally {
    http.stop();
  }
});

test('the toast follows visible Mini regions, keeps the composer gap and still dispatches Reveal', async ({ page, baseURL }, testInfo) => {
  test.skip(testInfo.project.name !== 'desktop', 'Desktop shell geometry fixture');
  const http = await attachmentServer(baseURL!);
  const receipt = '1234567890abcdef1234567890abcdef';
  try {
    await page.addInitScript((receiptId) => {
      for (const [key, value] of Object.entries({
        __AVIBE_ATTACHMENT_PROGRESS__: 1, __AVIBE_ATTACHMENT_ACTIONS__: 1,
        __AVIBE_DESKTOP_SHELL__: true, __AVIBE_MINI_OCCLUSION__: 1,
      })) Object.defineProperty(window, key, { value });
      document.addEventListener('click', (event) => {
        const link = event.target instanceof Element ? event.target.closest('a[href]') : null;
        if (!(link instanceof HTMLAnchorElement)) return;
        const url = new URL(link.href);
        const id = url.searchParams.get('avibe_attempt');
        if (id) {
          event.preventDefault();
          window.dispatchEvent(new CustomEvent('avibe:attachment-progress', {
            detail: { id, kind: 'saved', inDownloads: true, actions: { id: receiptId, platform: 'macos' } },
          }));
        } else if (url.host === 'attachment-action' && !event.defaultPrevented) {
          event.preventDefault();
          document.body.dataset.action = link.href;
          document.body.dataset.trusted = String(event.isTrusted);
          window.dispatchEvent(new CustomEvent('avibe:attachment-action-result', { detail: { id: receiptId, ok: true } }));
        }
      });
    }, receipt);
    // Model actual native hit regions as independent overlays that take
    // pointer input. Their coordinates match the native projection envelope.
    type Rect = [number, number, number, number];
    const projectMini = (rects: Rect[], scale = 1) => page.evaluate(({ rects, scale }) => {
      document.querySelectorAll('[data-test-mini]').forEach((element) => element.remove());
      for (const [left, top, right, bottom] of rects) {
        const overlay = Object.assign(document.createElement('div'), { textContent: 'Mini' });
        overlay.dataset.testMini = '';
        Object.assign(overlay.style, {
          position: 'fixed', left: `${left}px`, top: `${top}px`, width: `${right - left}px`,
          height: `${bottom - top}px`, zIndex: '9999', background: '#303242', color: '#fff',
          borderRadius: '12px', textAlign: 'center',
        });
        document.body.append(overlay);
      }
      window.__avibeMiniOcclusion = {
        sequence: (window.__avibeMiniOcclusion?.sequence ?? 0) + 1,
        geometry: { width: window.innerWidth * scale, rects: rects.map((rect) => rect.map((n) => n * scale)) },
      };
      window.dispatchEvent(new Event('avibe:mini-occlusion'));
    }, { rects, scale });
    await page.goto(http.url + fixture);
    await page.locator('a[download][href*="/known"]').click();
    const reveal = page.getByRole('link', { name: 'Show in Finder' });
    const toast = reveal.locator('../..');
    const bounds = async () => (await toast.boundingBox())!;
    await expect(reveal).toBeVisible();
    const baseline = await bounds();
    const composer = (await page.locator('[data-fixture-composer]').boundingBox())!;
    expect(baseline.y + baseline.height).toBeLessThan(composer.y);
    const right = baseline.x + baseline.width;
    const base = baseline.y + baseline.height;

    await projectMini([]);
    expect(await bounds()).toEqual(baseline);
    await capture(page, 'mini-hidden.png');
    await projectMini([[30, baseline.y, 120, base]]);
    expect(await bounds()).toEqual(baseline);
    await capture(page, 'mini-no-overlap.png');

    // Avatar without an overlapping bubble: no speculative displacement.
    await projectMini([[right - 105, base + 10, right, base + 125]]);
    expect(await bounds()).toEqual(baseline);
    await capture(page, 'avatar-only.png');

    const badge: Rect = [right - 34, base - 22, right, base + 10];
    await projectMini([badge], 2);
    const besideBadge = await bounds();
    expect(besideBadge.x + besideBadge.width).toBeLessThanOrEqual(badge[0] - 8);
    expect(besideBadge.y).toBe(baseline.y);
    await capture(page, 'badge-overlap.png');

    const bubble: Rect = [right - 274, baseline.y - 15, right + 12, base];
    await projectMini([bubble, badge]);
    const besideBubble = await bounds();
    expect(besideBubble.x + besideBubble.width).toBeLessThanOrEqual(bubble[0] - 8);
    expect(besideBubble.y + besideBubble.height).toBeLessThan(composer.y);
    await capture(page, 'default-right-corner.png');

    // A wide occupied panel leaves nowhere on either side at the same height.
    const expanded: Rect = [baseline.width - 60, baseline.y - 120, right + 12, base];
    await projectMini([expanded]);
    const above = await bounds();
    expect(above.x).toBe(baseline.x);
    expect(above.y + above.height).toBeLessThanOrEqual(expanded[1] - 8);
    await capture(page, 'expanded-vertical-fallback.png');
    await projectMini([]);
    expect(await bounds()).toEqual(baseline);

    await page.setViewportSize({ width: 800, height: 620 });
    const narrow = await bounds();
    const narrowMini: Rect = [narrow.x - 40, narrow.y - 100, 800, narrow.y + narrow.height];
    await projectMini([narrowMini]);
    const narrowAbove = await bounds();
    expect(narrowAbove.x).toBe(narrow.x);
    expect(narrowAbove.y + narrowAbove.height).toBeLessThanOrEqual(narrowMini[1] - 8);
    expect(narrowAbove.y).toBeGreaterThanOrEqual(8);
    await capture(page, 'narrow-desktop-fallback.png');
    await projectMini([]);
    expect(await bounds()).toEqual(narrow);

    await page.setViewportSize({ width: 1280, height: 720 });
    await projectMini([bubble, badge]);
    await reveal.click();
    await expect(page.locator('body')).toHaveAttribute('data-action', `avibe-app://attachment-action/reveal/${receipt}`);
    await expect(page.locator('body')).toHaveAttribute('data-trusted', 'true');
  } finally {
    http.stop();
  }
});

async function capture(page: import('@playwright/test').Page, filename: string) {
  const dir = process.env.AVIBE_ATTACHMENT_SCREENSHOTS;
  if (!dir) return;
  await mkdir(dir, { recursive: true });
  await page.screenshot({ path: resolve(dir, filename) });
}
