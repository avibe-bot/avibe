// Chromium-only Clear-Site-Data header clearing proofs. WebKit does not implement
// header-only Clear-Site-Data storage/cache eviction; its fallback script and
// Service Worker proofs run in retired.spec.ts.
import { expect, test } from '@playwright/test';
import { EMPTY, createRetiredAddressHarness } from './support';

const harness = createRetiredAddressHarness();

test('without the script, the header alone empties storage and leaves cookies alone', async ({ page }) => {
  harness.setMode('header-only');
  await page.goto(`${harness.origin}/`);
  await expect.poll(async () => (await harness.probe(page)).databases).toEqual([]);
  // The directive list never names cookies: a script-readable cookie survives the header.
  expect(await harness.probe(page)).toMatchObject({ ...EMPTY, local: [], cookie: 'script_cookie=1' });
  expect(harness.reports).toEqual([]);
  expect(await harness.servesPrivateFromCache(page)).toBe(false);
});

test("the answer to an open page's report clears the HTTP cache and nothing the page wrote", async ({ page }) => {
  // The page has emptied its own storage and left its write fence; script cannot reach the HTTP cache.
  expect(await harness.servesPrivateFromCache(page)).toBe(true);
  harness.setMode('retired');
  const cleared = await page.evaluate(async () => {
    localStorage.clear();
    localStorage.setItem('avibe.sign-out-generation.v1', '1763700000000');
    const response = await fetch('/__avibe/address-cleared', { method: 'POST', body: '', credentials: 'same-origin' });
    return { marker: response.headers.get('X-Avibe-Address'), status: response.status };
  });
  expect(cleared).toEqual({ marker: 'retired', status: 204 });
  expect(await harness.servesPrivateFromCache(page)).toBe(false);
  expect((await harness.probe(page)).local).toEqual(['avibe.sign-out-generation.v1']);
});
