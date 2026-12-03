import { expect, test } from '@playwright/test';
import { copy } from '../support/copy';
import { GUIDE, SOURCES, badge, openCitationFixture } from './support';

// PR-gating zero-egress boundary (desktop Chromium, en) and its mobile/WebKit
// counterparts (nightly): rendering and previewing a citation must issue zero
// requests to the cited site until the reader explicitly opens it.
test.describe('en', () => {
  let citedSiteRequests = 0;

  test.beforeEach(async ({ page, context }) => {
    citedSiteRequests = 0;
    await openCitationFixture(page, context, 'en', () => {
      citedSiteRequests += 1;
    });
  });

  test('the cited page is reachable and nothing is fetched before that (en)', async ({
    page, context, isMobile,
  }, testInfo) => {
    const first = badge(page, SOURCES[0], 'en');
    await expect(first).toBeVisible();

    if (isMobile) {
      // No hover on a phone: the first tap must reveal the preview instead of
      // navigating, or the reader can never see what they are about to open.
      await first.tap();
    } else {
      await first.hover();
    }
    await expect(page.getByText(SOURCES[0].title, { exact: true })).toBeVisible();
    await expect(page.getByText(SOURCES[0].label, { exact: true }).last()).toBeVisible();
    await expect(page).toHaveURL(/fixture\.html$/);
    // `animations: 'disabled'` finishes the panel's fade-in first, so the shot
    // shows the settled preview instead of whatever opacity it was passing through.
    await page.screenshot({ path: testInfo.outputPath('preview-en.png'), scale: 'css', animations: 'disabled' });

    // Rendering and previewing a citation reads only what the backend already
    // sent: no page, no favicon, no metadata request to the cited site.
    expect(citedSiteRequests).toBe(0);

    const opened = context.waitForEvent('page');
    if (isMobile) {
      // …and the next tap follows the link.
      await first.tap();
    } else {
      await page.getByRole('link', { name: copy('chat.citation.open', undefined, 'en'), exact: true })
        .click();
    }
    const source = await opened;
    await expect(source).toHaveURL(GUIDE);
    expect(citedSiteRequests).toBe(1);
    await source.close();
  });
});
