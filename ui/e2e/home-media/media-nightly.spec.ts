// Nightly home-media voice capture and directory-picker focus details.
import { expect, test } from '../support/browserTest';
import en from '../../src/i18n/en.json' with { type: 'json' };
import { input, open, send, writes } from './mediaSupport';

test('real microphone capture before any session supports cancel, final transcription, Settings and Send', async ({ page }) => {
  await open(page);
  await input(page).fill('原始草稿');
  await page.getByRole('button', { name: en.chat.compose.voice, exact: true }).click();
  await expect(page.getByRole('button', { name: en.chat.compose.stopRecording, exact: true })).toBeVisible();
  await page.getByRole('button', { name: en.chat.compose.cancelRecording, exact: true }).click();
  await expect(input(page)).toHaveValue('原始草稿');
  await page.getByRole('button', { name: en.chat.compose.voice, exact: true }).click();
  await expect(page.getByRole('button', { name: en.chat.compose.stopRecording, exact: true })).toBeVisible();
  await expect.poll(async () => page.locator('span').filter({ hasText: /^0:01$/ }).count()).toBeGreaterThan(0);
  await page.getByTestId('settings-entry').click();
  await page.getByRole('button', { name: 'Back to app' }).click();
  await page.getByRole('button', { name: en.chat.compose.stopRecording, exact: true }).click();
  await expect(input(page)).toHaveValue(/请整理中文发布说明。/);
  expect(await writes(page, '/api/sessions')).toEqual([]);
  expect(await writes(page, '/messages')).toEqual([]);
  expect(await writes(page, '/api/asr/transcribe')).not.toEqual([]);
  await send(page).click();
  await expect(page.getByTestId('conversation')).toBeVisible();
  expect(await writes(page, '/messages')).toHaveLength(1);
});

test('voice failure retains the recording for explicit retry while preserving the surrounding draft', async ({ page }) => {
  await open(page);
  await input(page).fill('上下文：');
  // Every automatic attempt fails (one and two retries), so the take is left for the user.
  await page.evaluate(() => { window.homeMedia.asrFailures = 3; });
  await input(page).focus();
  await page.keyboard.press('Alt+z');
  await expect(page.getByRole('button', { name: en.chat.compose.stopRecording, exact: true })).toBeVisible();
  await expect.poll(async () => page.locator('span').filter({ hasText: /^0:01$/ }).count()).toBeGreaterThan(0);
  await page.keyboard.press('Alt+z');
  await expect(page.getByRole('button', { name: en.chat.compose.voiceRetry, exact: true })).toBeVisible({ timeout: 15_000 });
  await expect(input(page)).toHaveValue('上下文：');
  expect(await writes(page, '/api/sessions')).toEqual([]);
  await page.getByRole('button', { name: en.chat.compose.voiceRetry, exact: true }).click();
  await expect(input(page)).toHaveValue(/上下文：.*请整理中文发布说明。/);
  await expect(send(page)).toBeEnabled();
});

test('directory picker remains keyboard-contained and its footer reachable on a short narrow viewport', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 440 });
  await open(page);
  await page.getByRole('button', { name: en.newSession.newProject, exact: true }).click();
  const dialog = page.getByRole('dialog');
  const select = dialog.getByRole('button', { name: en.directoryBrowser.select, exact: true });
  await expect(select).toBeInViewport();
  await select.focus();
  for (let i = 0; i < 18; i++) await page.keyboard.press('Tab');
  expect(await dialog.evaluate((node) => node.contains(document.activeElement))).toBe(true);
  expect(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth)).toBe(false);
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
  await expect(input(page)).toBeVisible();
});
