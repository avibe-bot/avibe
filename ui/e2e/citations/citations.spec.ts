import { expect, test } from '@playwright/test';
import { copy } from '../support/copy';
import { GUIDE, SOURCES, badge, openCitationFixture } from './support';

// Remaining citation layout, tap-target, keyboard, and zh preview checks
// (runs in nightly; the en zero-egress boundary lives in citations-egress.spec.ts).
for (const locale of ['en', 'zh'] as const) {
  test.describe(locale, () => {
    let citedSiteRequests = 0;

    test.beforeEach(async ({ page, context }) => {
      citedSiteRequests = 0;
      await openCitationFixture(page, context, locale, () => {
        citedSiteRequests += 1;
      });
    });

    test(`badges stay compact and inline (${locale})`, async ({ page }, testInfo) => {
      const reference = (await page.getByText('Reference badge', { exact: true }).boundingBox())!;

      for (const source of SOURCES) {
        const bounds = (await badge(page, source, locale).boundingBox())!;
        expect(bounds.height).toBeLessThanOrEqual(reference.height);
        expect(bounds.height).toBeLessThan(30);
      }

      // The property that makes them "compact": three sources in one sentence
      // leave that line exactly as tall as an uncited line of the same answer.
      const plain = (await page.getByText('Plain answer line without any citation.').boundingBox())!;
      const row = (await page.getByText('Three in a row.').boundingBox())!;
      expect(row.height).toBeCloseTo(plain.height, 0);

      // The grammar quoted in a code example is text, not a badge.
      await expect(page.locator('pre code')).toContainText('cite');
      await expect(page.locator('pre a')).toHaveCount(0);
      // An unresolved ref keeps its label as plain prose — never as a link.
      await expect(page.getByText('(source unavailable)')).toBeVisible();
      await expect(page.getByRole('link', { name: /source unavailable/ })).toHaveCount(0);
      // A link the answer worded itself points at source 1's page and is still
      // not a badge: the attribution belongs to the link the backend wrote, not
      // to every link that happens to go there.
      const prose = page.getByRole('link', { name: 'the web search guide', exact: true });
      await expect(prose).toHaveAttribute('href', GUIDE);
      await expect(prose).not.toHaveAttribute('data-citation-index', /.*/);
      await expect(page.locator('a[data-citation-index]')).toHaveCount(5);

      await page.screenshot({ path: testInfo.outputPath(`compact-${locale}.png`), scale: 'css' });
    });

    if (locale === 'zh') {
      test(`the cited page is reachable and nothing is fetched before that (${locale})`, async ({
        page, context, isMobile,
      }, testInfo) => {
        const first = badge(page, SOURCES[0], locale);
        await expect(first).toBeVisible();

        if (isMobile) {
          await first.tap();
        } else {
          await first.hover();
        }
        await expect(page.getByText(SOURCES[0].title, { exact: true })).toBeVisible();
        await expect(page.getByText(SOURCES[0].label, { exact: true }).last()).toBeVisible();
        await expect(page).toHaveURL(/fixture\.html$/);
        await page.screenshot({ path: testInfo.outputPath(`preview-${locale}.png`), scale: 'css', animations: 'disabled' });

        expect(citedSiteRequests).toBe(0);

        const opened = context.waitForEvent('page');
        if (isMobile) {
          await first.tap();
        } else {
          await page.getByRole('link', { name: copy('chat.citation.open', undefined, locale), exact: true })
            .click();
        }
        const source = await opened;
        await expect(source).toHaveURL(GUIDE);
        expect(citedSiteRequests).toBe(1);
        await source.close();
      });
    }

    test(`a tap on a badge never reaches its neighbour (${locale})`, async ({ page, isMobile }) => {
      test.skip(!isMobile, 'the touch hit area only exists below the md breakpoint');
      const row = page.locator('p', { hasText: 'Three in a row.' }).last();
      const chips = row.getByRole('link');
      await expect(chips).toHaveCount(3);

      const owners = await row.evaluate((node) => {
        const badges = Array.from(node.querySelectorAll('a[data-citation-index]')) as HTMLElement[];
        return badges.flatMap((item) => {
          const box = item.getBoundingClientRect();
          const points: Array<[number, number]> = [
            [box.left + 1, box.top + box.height / 2],
            [box.right - 1, box.top + box.height / 2],
            [box.left + box.width / 2, box.top + 1],
            [box.left + box.width / 2, box.bottom - 1],
          ];
          return points.map(([x, y]) => {
            const hit = document.elementFromPoint(x, y) as HTMLElement | null;
            const owner = hit?.closest('a[data-citation-index]') as HTMLElement | null;
            return `${item.dataset.citationIndex}->${owner?.dataset.citationIndex ?? 'none'}`;
          });
        });
      });
      expect(owners.filter((pair) => pair !== `${pair.split('->')[0]}->${pair.split('->')[0]}`)).toEqual([]);

      const box = (await chips.first().boundingBox())!;
      await chips.first().tap({ position: { x: box.width - 1, y: box.height / 2 } });
      await expect(page.getByText(SOURCES[0].title, { exact: true })).toBeVisible();
      await expect(page.getByText(SOURCES[1].title, { exact: true })).toHaveCount(0);
    });

    test(`a badge opens its source from the keyboard (${locale})`, async ({ page, context }) => {
      const first = badge(page, SOURCES[0], locale);
      await first.focus();

      await expect(page.getByText(SOURCES[0].title, { exact: true })).toBeVisible();
      await expect(first).toBeFocused();

      const opened = context.waitForEvent('page');
      await page.keyboard.press('Enter');
      await expect(await opened).toHaveURL(GUIDE);
    });
  });
}
