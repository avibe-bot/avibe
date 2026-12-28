// Nightly directory-picker focus details. Voice before a first message is held by e2e/voice-shortcut.
import { expect, test } from '../support/browserTest';
import en from '../../src/i18n/en.json' with { type: 'json' };
import { open, picker } from './sheetSuspensionSupport';

test('directory picker remains keyboard-contained and its footer reachable on a short narrow viewport', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 440 });
  await open(page);
  await page.getByRole('button', { name: en.projects.newProject, exact: true }).click();
  const dialog = picker(page);
  const select = dialog.getByRole('button', { name: en.directoryBrowser.select, exact: true });
  await expect(select).toBeInViewport();
  await select.focus();
  for (let i = 0; i < 18; i++) await page.keyboard.press('Tab');
  expect(await dialog.evaluate((node) => node.contains(document.activeElement))).toBe(true);
  expect(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth)).toBe(false);
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
});
