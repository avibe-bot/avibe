import { expect, test, type Page } from '../support/browserTest';

const transcript = (page: Page) => page.getByTestId('chat-transcript');
const IMAGE = '<svg xmlns="http://www.w3.org/2000/svg" width="640" height="420"><rect width="640" height="420" fill="#8ab"/></svg>';

test('registered fixture images resolve to real /lab-media/ assets and never degrade to blank data URLs', async ({ page }) => {
  const requestedMedia = new Set<string>();
  await page.route('**/api/**', (route) => route.fulfill({ status: 503, json: { error: 'No backend in this fixture' } }));
  await page.route('**/lab-media/**', async (route) => {
    requestedMedia.add(route.request().url());
    await route.fulfill({ status: 200, contentType: 'image/svg+xml', body: IMAGE });
  });

  await page.goto('/e2e/chat-scroll/fixture.html?delay=0&count=60');
  await expect(transcript(page).locator('[data-message-id]').first()).toBeVisible();

  const images = transcript(page).locator('img');
  const count = await images.count();
  expect(count).toBeGreaterThan(0);

  const srcs = await images.evaluateAll((els) => els.map((el) => (el as HTMLImageElement).src));
  for (const src of srcs) {
    expect(src.startsWith('data:'), `fixture image degraded to data URL: ${src}`).toBe(false);
    expect(src).toMatch(/\/lab-media\/lab-img-\d+\.svg$/);
  }

  const target = images.last();
  await page.evaluate(() => window.__scrollLab.reader());
  await target.scrollIntoViewIfNeeded();
  await expect.poll(() => target.evaluate((el: HTMLImageElement) => ({
    src: el.src,
    complete: el.complete,
    naturalWidth: el.naturalWidth,
    naturalHeight: el.naturalHeight,
  }))).toEqual({
    src: expect.stringMatching(/\/lab-media\/lab-img-\d+\.svg$/),
    complete: true,
    naturalWidth: 640,
    naturalHeight: 420,
  });

  const resolvedSrc = await target.evaluate((el: HTMLImageElement) => el.src);
  expect(requestedMedia.has(resolvedSrc)).toBe(true);
});

test('when /api/media/<token>/thumb errors, ChatImage falls back via onError and loads the original fixture asset', async ({ page }) => {
  const requestedMedia: Array<{ url: string; status: number }> = [];
  await page.route('**/api/**', (route) => route.fulfill({ status: 503, json: { error: 'No backend in this fixture' } }));
  await page.route('**/lab-media/**', async (route) => {
    const url = route.request().url();
    if (url.endsWith('-thumb-fail.svg')) {
      requestedMedia.push({ url, status: 500 });
      await route.fulfill({ status: 500, contentType: 'text/plain', body: 'thumb generation failed' });
      return;
    }
    requestedMedia.push({ url, status: 200 });
    await route.fulfill({ status: 200, contentType: 'image/svg+xml', body: IMAGE });
  });

  await page.goto('/e2e/chat-scroll/fixture.html?delay=0&count=60&failThumb=1');
  await expect(transcript(page).locator('[data-message-id]').first()).toBeVisible();

  const target = transcript(page).locator('img').last();
  await page.evaluate(() => window.__scrollLab.reader());
  await target.scrollIntoViewIfNeeded();

  // ChatImage should recover from the failing thumb URL and load the original asset with real dimensions.
  await expect.poll(() => target.evaluate((el: HTMLImageElement) => ({
    src: el.src,
    complete: el.complete,
    naturalWidth: el.naturalWidth,
    naturalHeight: el.naturalHeight,
  }))).toEqual({
    src: expect.stringMatching(/\/lab-media\/lab-img-\d+\.svg$/),
    complete: true,
    naturalWidth: 640,
    naturalHeight: 420,
  });

  const finalSrc = await target.evaluate((el: HTMLImageElement) => el.src);
  const tokenMatch = /\/lab-media\/(lab-img-\d+)\.svg$/.exec(finalSrc);
  expect(tokenMatch).not.toBeNull();
  const token = tokenMatch![1];

  const thumbRequestIndex = requestedMedia.findIndex(
    (entry) => entry.url.endsWith(`/lab-media/${token}-thumb-fail.svg`) && entry.status === 500,
  );
  const originalRequestIndex = requestedMedia.findIndex(
    (entry) => entry.url.endsWith(`/lab-media/${token}.svg`) && entry.status === 200,
  );
  expect(thumbRequestIndex, `expected failing thumb request for ${token}: ${JSON.stringify(requestedMedia)}`).toBeGreaterThanOrEqual(0);
  expect(originalRequestIndex, `expected original fallback request for ${token}: ${JSON.stringify(requestedMedia)}`).toBeGreaterThan(thumbRequestIndex);
});

test('when both thumb and original return 404 no-store first, ChatImage re-requests the exact URL on focus without moving the box', async ({ page }) => {
  // Stub native and fallback clipboard paths on the host desktop, and render a
  // single message carrying ?w=&h= hints (the real agent-image contract) so the
  // reserved box is established before the picture arrives.
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: async () => undefined, readText: async () => '' },
    });
    document.execCommand = () => false;
    (window as unknown as { __realRows?: Array<Record<string, string | null>> }).__realRows = [{
      id: 'msg_retry_1',
      scope_id: 'web:scroll-lab',
      platform: 'web',
      author: 'agent',
      type: 'result',
      source: 'agent',
      author_id: null,
      author_name: 'vibey',
      native_message_id: null,
      content_text: 'Here is the chart:\n\n![chart](/api/media/lab-img-1?w=640&h=420)\n\nDone.',
      content_json: null,
      metadata_json: null,
      created_at: '2026-12-26T12:00:00Z',
      updated_at: '2026-12-26T12:00:00Z',
      delivered_at: '2026-12-26T12:00:00Z',
      read_at: '2026-12-26T12:00:00Z',
    }];
  });

  let allowMedia = false;
  const requests: Array<{ url: string; status: number }> = [];

  await page.route('**/api/**', (route) => route.fulfill({ status: 503, json: { error: 'No backend in this fixture' } }));
  await page.route('**/lab-media/**', async (route) => {
    const url = route.request().url();
    if (!allowMedia) {
      requests.push({ url, status: 404 });
      await route.fulfill({
        status: 404,
        headers: { 'Cache-Control': 'private, no-store' },
        contentType: 'application/json',
        body: '{"error":"not_found"}',
      });
      return;
    }
    requests.push({ url, status: 200 });
    await route.fulfill({
      status: 200,
      headers: { 'Cache-Control': 'private, no-cache' },
      contentType: 'image/svg+xml',
      body: IMAGE,
    });
  });

  await page.goto('/e2e/chat-scroll/fixture.html?delay=0&failThumb=1');
  await expect(transcript(page).locator('[data-message-id="msg_retry_1"]')).toBeVisible();

  await expect.poll(() => requests.length).toBeGreaterThanOrEqual(2);
  expect(requests[0].url).toMatch(/\/lab-media\/lab-img-1-thumb-fail\.svg$/);
  expect(requests[0].status).toBe(404);
  expect(requests[1].url).toMatch(/\/lab-media\/lab-img-1\.svg$/);
  expect(requests[1].status).toBe(404);

  const wrapper = transcript(page).locator('img').first().locator('..');
  const boxBefore = await wrapper.boundingBox();
  expect(boxBefore).not.toBeNull();
  expect(boxBefore!.height).toBeGreaterThan(100);

  // Folder starts answering; return-to-focus triggers an immediate retry with the exact same thumb URL.
  allowMedia = true;
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));

  await expect.poll(() => transcript(page).locator('img').first().evaluate((el: HTMLImageElement) => ({
    src: el.getAttribute('src'),
    complete: el.complete,
    naturalWidth: el.naturalWidth,
    naturalHeight: el.naturalHeight,
  }))).toEqual({
    src: '/lab-media/lab-img-1-thumb-fail.svg',
    complete: true,
    naturalWidth: 640,
    naturalHeight: 420,
  });

  // Exact same address (nothing appended), and reserved box did not shift.
  const recovered = requests.filter((r) => r.status === 200);
  expect(recovered).toHaveLength(1);
  expect(recovered[0].url).toBe(requests[0].url);
  const boxAfter = await wrapper.boundingBox();
  expect(boxAfter).toEqual(boxBefore);

  // Healthy image is never requested again on another focus.
  const countAfterLoad = requests.length;
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await page.waitForTimeout(200);
  expect(requests.length).toBe(countAfterLoad);
});

test('when both thumb and original return 404 no-store first, ChatImage recovers automatically on the 5s timer', async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: async () => undefined, readText: async () => '' },
    });
    document.execCommand = () => false;
  });

  let allowMedia = false;
  const requestsByToken = new Map<string, Array<{ url: string; status: number }>>();

  await page.route('**/api/**', (route) => route.fulfill({ status: 503, json: { error: 'No backend in this fixture' } }));
  await page.route('**/lab-media/**', async (route) => {
    const url = route.request().url();
    const match = /\/lab-media\/(lab-img-\d+)(?:-thumb-fail)?\.svg$/.exec(url);
    const token = match?.[1] ?? 'other';
    const list = requestsByToken.get(token) ?? [];
    requestsByToken.set(token, list);
    if (!allowMedia) {
      list.push({ url, status: 404 });
      await route.fulfill({
        status: 404,
        headers: { 'Cache-Control': 'private, no-store' },
        contentType: 'application/json',
        body: '{"error":"not_found"}',
      });
      return;
    }
    list.push({ url, status: 200 });
    await route.fulfill({
      status: 200,
      headers: { 'Cache-Control': 'private, no-cache' },
      contentType: 'image/svg+xml',
      body: IMAGE,
    });
  });

  await page.goto('/e2e/chat-scroll/fixture.html?delay=0&count=60&failThumb=1');
  await expect(transcript(page).locator('[data-message-id]').first()).toBeVisible();

  const targetImg = transcript(page).locator('img').last();
  await page.evaluate(() => window.__scrollLab.reader());
  await targetImg.scrollIntoViewIfNeeded();

  const initialSrc = await targetImg.evaluate((el: HTMLImageElement) => el.getAttribute('src') ?? '');
  const targetToken = /\/lab-media\/(lab-img-\d+)(?:-thumb-fail)?\.svg$/.exec(initialSrc)![1];
  await expect.poll(() => (requestsByToken.get(targetToken) ?? []).length).toBeGreaterThanOrEqual(2);

  // Folder starts answering while the 5s backoff timer waits.
  allowMedia = true;
  await expect.poll(
    () => transcript(page).locator('img').last().evaluate((el: HTMLImageElement) => ({
      complete: el.complete,
      naturalWidth: el.naturalWidth,
      naturalHeight: el.naturalHeight,
    })),
    { timeout: 10_000 },
  ).toEqual({ complete: true, naturalWidth: 640, naturalHeight: 420 });

  const allForTarget = requestsByToken.get(targetToken)!;
  const recovered = allForTarget.filter((r) => r.status === 200);
  expect(recovered).toHaveLength(1);
  expect(recovered[0].url).toBe(allForTarget[0].url);
});

test('a broken image without stored dimensions and with alt text holds its row height steady across a failing retry', async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: async () => undefined, readText: async () => '' },
    });
    document.execCommand = () => false;
    (window as unknown as { __realRows?: Array<Record<string, string | null>> }).__realRows = [{
      id: 'msg_nodims_1',
      scope_id: 'web:scroll-lab',
      platform: 'web',
      author: 'agent',
      type: 'result',
      source: 'agent',
      author_id: null,
      author_name: 'vibey',
      native_message_id: null,
      content_text: 'Before\n\n![chart](/api/media/lab-img-1)\n\nAfter',
      content_json: null,
      metadata_json: null,
      created_at: '2026-12-26T12:00:00Z',
      updated_at: '2026-12-26T12:00:00Z',
      delivered_at: '2026-12-26T12:00:00Z',
      read_at: '2026-12-26T12:00:00Z',
    }];
  });

  let requests = 0;
  let releaseRetry = () => {};
  let retryInFlightResolve = () => {};
  const retryInFlight = new Promise<void>((resolve) => { retryInFlightResolve = resolve; });

  await page.route('**/api/**', (route) => route.fulfill({ status: 503, json: { error: 'No backend in this fixture' } }));
  await page.route('**/lab-media/**', async (route) => {
    requests += 1;
    // Pause the 3rd request (the retry's thumb fetch) so we can measure row height mid-retry.
    if (requests === 3) {
      retryInFlightResolve();
      await new Promise<void>((resolve) => { releaseRetry = resolve; });
    }
    await route.fulfill({
      status: 404,
      headers: { 'Cache-Control': 'private, no-store' },
      contentType: 'application/json',
      body: '{"error":"not_found"}',
    });
  });

  await page.goto('/e2e/chat-scroll/fixture.html?delay=0&failThumb=1');
  const message = transcript(page).locator('[data-message-id="msg_nodims_1"]');
  await expect(message).toBeVisible();
  await expect.poll(() => requests).toBe(2);

  const imageParagraph = message.locator('p').filter({ has: page.locator('img') });
  const heightBefore = (await imageParagraph.boundingBox())!.height;

  // Trigger a focus retry and measure paragraph height WHILE the retry request is in flight.
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await retryInFlight;
  const heightMidRetry = (await imageParagraph.boundingBox())!.height;
  expect(heightMidRetry).toBe(heightBefore);

  // Release the retry (still 404 -> falls back to original 404) and confirm height stays unchanged.
  releaseRetry();
  await expect.poll(() => requests).toBe(4);
  const heightAfter = (await imageParagraph.boundingBox())!.height;
  expect(heightAfter).toBe(heightBefore);
});
