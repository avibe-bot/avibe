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
