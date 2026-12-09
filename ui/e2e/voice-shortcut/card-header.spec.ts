import { expect, test } from '../support/browserTest';

// Regression guard for VoiceCard's header row at 390 px width with a 60-character title:
// the locked chip (mint and near-cap gold), interrupted chip, and holding timer must stay on
// one line without shrinking or overflowing, while the long title truncates with an ellipsis.
test.describe('VoiceCard header with 60-character title at 390 px', () => {
  test.use({ viewport: { width: 390, height: 844 } });

  for (const lang of ['zh', 'en'] as const) {
    test(`keeps status chip and timer on one line while truncating the title (${lang})`, async ({ page }) => {
      await page.goto(`/e2e/voice-shortcut/fixture.html?surface=card-header&lang=${lang}`);
      const cases = ['session-locked', 'session-near-cap', 'session-holding', 'avatar-locked', 'session-interrupted'] as const;

      for (const name of cases) {
        const container = page.locator(`[data-card-case="${name}"]`);
        await expect(container).toBeVisible();

        const metrics = await container.evaluate((el) => {
          const header = el.querySelector('.flex.items-center.gap-2.text-xs') as HTMLElement;
          const title = header.querySelector('.truncate') as HTMLElement;
          const status = header.lastElementChild as HTMLElement;

          // Measure the line count of every non-empty text node inside the status chip/timer.
          const walker = document.createTreeWalker(status, NodeFilter.SHOW_TEXT);
          const lineCounts: number[] = [];
          let textNode = walker.nextNode();
          while (textNode) {
            if (textNode.textContent?.trim()) {
              const range = document.createRange();
              range.selectNodeContents(textNode);
              lineCounts.push(range.getClientRects().length);
            }
            textNode = walker.nextNode();
          }

          const statusRect = status.getBoundingClientRect();
          const titleRect = title.getBoundingClientRect();
          const headerRect = header.getBoundingClientRect();
          return {
            lineCounts,
            statusHeight: statusRect.height,
            statusScrollWidth: status.scrollWidth,
            statusClientWidth: status.clientWidth,
            statusRightOverflow: statusRect.right - headerRect.right,
            titleTruncated: title.scrollWidth > title.clientWidth,
            titleOverflow: getComputedStyle(title).textOverflow,
            titleWidth: titleRect.width,
          };
        });

        // Every text run in the chip/timer sits on a single line and fits inside its pill.
        expect(metrics.lineCounts.length, `${lang}/${name} has status text`).toBeGreaterThan(0);
        for (const lines of metrics.lineCounts) {
          expect(lines, `${lang}/${name} status text must stay on 1 line`).toBe(1);
        }
        expect(metrics.statusHeight, `${lang}/${name} status height`).toBeLessThanOrEqual(26);
        expect(metrics.statusScrollWidth, `${lang}/${name} status no horizontal overflow`).toBeLessThanOrEqual(metrics.statusClientWidth + 1);
        expect(metrics.statusRightOverflow, `${lang}/${name} status stays inside header`).toBeLessThanOrEqual(1);

        // The 60-character title gives way and truncates with an ellipsis.
        expect(metrics.titleTruncated, `${lang}/${name} title truncates`).toBe(true);
        expect(metrics.titleOverflow, `${lang}/${name} title uses ellipsis`).toBe('ellipsis');
        expect(metrics.titleWidth, `${lang}/${name} title still visible`).toBeGreaterThan(100);
      }
    });
  }
});
