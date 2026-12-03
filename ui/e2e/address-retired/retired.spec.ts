// Cross-engine retired-address clearing proofs (Chromium and WebKit).
// Chromium-only Clear-Site-Data header tests live in retired.chromium-headers.spec.ts
// so WebKit executes all three applicable proofs with zero skips.
import { expect, test } from '@playwright/test';
import {
  EMPTY,
  createRetiredAddressHarness,
  expectOnlyTheFence,
  fixture,
  held,
} from './support';

const harness = createRetiredAddressHarness();

test('one visit to the retired address empties the origin and reports the receipt', async ({ page, browserName }) => {
  harness.setMode('retired');
  const response = await page.goto(`${harness.origin}/sessions/abc`);
  expect(response?.status()).toBe(410);
  await expect.poll(() => harness.reports).toEqual([fixture.receipt]);
  const after = await harness.probe(page);
  expect(after).toMatchObject({ databases: [], caches: [] });
  expectOnlyTheFence(after.local, browserName);
  // With the header, a registration the page controlled can still be listed in
  // WebKit afterwards. The script-only and worker cases below show it removed.
  if (browserName === 'chromium') {
    expect(after).toMatchObject({ workers: 0, cookie: '' });
    expect(await harness.servesPrivateFromCache(page)).toBe(false);
  }
});

test('without the header, the page script alone empties the origin', async ({ page, browserName }) => {
  harness.setMode('script-only');
  await page.goto(`${harness.origin}/`);
  await expect.poll(() => harness.reports).toEqual([fixture.receipt]);
  const after = await harness.probe(page);
  expect(after).toMatchObject({ ...EMPTY, cookie: '' });
  expectOnlyTheFence(after.local, browserName);
});

test('a worker that updates from the retired address removes itself and what it can reach', async ({ page }) => {
  harness.setMode('worker-only');
  await page.goto(`${harness.origin}/`);
  await page.evaluate(async () => {
    await (await navigator.serviceWorker.getRegistration())?.update();
  });
  await expect.poll(async () => (await held(page)).workers).toBe(0);
  await expect.poll(async () => (await held(page)).databases).toEqual([]);
  expect((await held(page)).caches).toEqual([]);
});
