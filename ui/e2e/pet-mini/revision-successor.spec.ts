import { mkdirSync } from 'node:fs';
import { join } from 'node:path';

import { expect, test, type Page } from '@playwright/test';

// Pet mini E2E & zh light/dark screenshots for revision_successor rows:
// - First moment: right after a late reply splits, the Pet shows the newer
//   successor words and its live buttons (never the older restored words).
// - Last moment: after the Bot answers with a new `result`, the Pet shows the
//   Bot's new answer (and neither the successor nor its old buttons).

const SHOTS_DIR = process.env.PET_SHOTS_DIR || '';
const SHOTS_PHASE = process.env.PET_SHOTS_PHASE || 'after';

async function stubClipboard(page: Page) {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        writeText: async () => undefined,
        readText: async () => '',
        write: async () => undefined,
        read: async () => [],
      },
    });
    const origExecCommand = document.execCommand?.bind(document);
    document.execCommand = (cmd: string, ...args: unknown[]) => {
      if (cmd.toLowerCase() === 'copy' || cmd.toLowerCase() === 'cut') return true;
      return origExecCommand ? origExecCommand(cmd, ...(args as [boolean?, string?])) : false;
    };
  });
}

async function openPetHistory(page: Page, url: string, theme: 'light' | 'dark') {
  await stubClipboard(page);
  await page.emulateMedia({ colorScheme: theme, reducedMotion: 'reduce' });
  await page.goto(url);
  await page.evaluate((nextTheme) => {
    document.documentElement.dataset.theme = nextTheme;
  }, theme);
  // Click Vibey's avatar once to open the Pet's history panel.
  const avatar = page.locator('.pet-mini-avatar-button').first();
  await expect(avatar).toBeVisible();
  await avatar.click();
  await expect(page.locator('.pet-mini-detail.is-open')).toBeVisible();
  await page.evaluate(async () => {
    await Promise.all(
      document
        .getAnimations()
        .filter((animation) => animation.effect?.getTiming().iterations !== Infinity)
        .map((animation) => animation.finished.catch(() => {})),
    );
  });
}

for (const theme of ['light', 'dark'] as const) {
  test(`Pet zh (${theme}): first moment shows successor words + live buttons, and tapping omits held_revision`, async ({
    page,
  }) => {
    await openPetHistory(page, '/e2e/pet-mini/fixture.html?scenario=successor&lang=zh&revise=1', theme);

    if (SHOTS_DIR) {
      mkdirSync(SHOTS_DIR, { recursive: true });
      await page.waitForTimeout(150);
      await page.screenshot({
        path: join(SHOTS_DIR, `${SHOTS_PHASE}-first-moment-zh-${theme}.png`),
      });
    }

    const detail = page.locator('.pet-mini-detail.is-open');
    await expect(detail).toContainText('复验提前做完了，通过');
    await expect(detail).not.toContainText('试用登录已经改好');
    const button = detail.getByRole('button', { name: '可以，周一十点' });
    await expect(button).toBeVisible();
    await expect(detail.getByRole('button', { name: '还是周三' })).toBeVisible();

    // Tapping a successor's button sends plain quick_reply_for without held_revision,
    // and viewing the successor never triggers mark-read.
    await button.click();
    await expect
      .poll(() => page.evaluate(() => window.petFixtureSends.length))
      .toBe(1);
    const sends = await page.evaluate(() => window.petFixtureSends);
    expect(sends[0]).toEqual({
      sessionId: 'ses_main',
      payload: {
        text: '可以，周一十点',
        metadata: {
          quick_reply_for: 'm_succ',
          input_surface: 'mini',
        },
      },
    });
    const markReads = await page.evaluate(() => window.petFixtureMarkReads);
    expect(markReads).toEqual([]);
  });

  test(`Pet zh (${theme}): last moment after Bot answers shows the new result and drops successor buttons`, async ({
    page,
  }) => {
    await openPetHistory(
      page,
      '/e2e/pet-mini/fixture.html?scenario=successor-answered&lang=zh&revise=1',
      theme,
    );

    if (SHOTS_DIR) {
      mkdirSync(SHOTS_DIR, { recursive: true });
      await page.waitForTimeout(150);
      await page.screenshot({
        path: join(SHOTS_DIR, `${SHOTS_PHASE}-last-moment-zh-${theme}.png`),
      });
    }

    const detail = page.locator('.pet-mini-detail.is-open');
    await expect(detail).toContainText('好的，先上不含试用登录的那一半。');
    await expect(detail).not.toContainText('复验提前做完了，通过');
    await expect(detail.getByRole('button', { name: '可以，周一十点' })).toHaveCount(0);
  });
}
