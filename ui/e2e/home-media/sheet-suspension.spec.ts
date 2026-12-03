// PR-gating sheet-suspension data-loss and duplicate-submission proofs.
// Directory-picker and project-creation UX details live in sheet-suspension-nightly.spec.ts.
import { expect, test } from '../support/browserTest';
import en from '../../src/i18n/en.json' with { type: 'json' };
import {
  back,
  draft,
  open,
  registerUnexpectedRequestsAfterEach,
  send,
  settings,
  writes,
} from './sheetSuspensionSupport';

registerUnexpectedRequestsAfterEach();

for (const outcome of ['success', 'rejected', 'unknown', 'network'] as const) {
  test(`admitted POST ${outcome} during Settings preserves its result without hidden navigation or automatic resend`, async ({ page }) => {
    await open(page);
    await draft(page).fill('只执行一次，保留结果');
    await page.evaluate((outcome) => { window.homeMedia.holdMessage = true; window.homeMedia.messageMode = outcome; }, outcome);
    await send(page).click();
    await expect.poll(async () => (await writes(page, '/messages')).length).toBe(1);
    await settings(page);
    await page.evaluate(() => window.homeMedia.releaseMessage());
    await expect.poll(() => page.evaluate(() => window.homeMedia.messageCompletions)).toBe(1);
    await expect(page.getByTestId('settings-foreground')).toBeVisible();
    await expect(page.getByTestId('sheet-logical-open')).toHaveText('true');
    expect(await writes(page, '/messages')).toHaveLength(1);
    await back(page);
    if (outcome === 'success') {
      await expect(page.getByTestId('conversation')).toContainText('ses-1');
      await expect(page.getByTestId('sheet-logical-open')).toHaveText('false');
      expect(await page.getByTestId('handoff').textContent()).toBe('null');
    } else {
      await expect(draft(page)).toHaveValue('只执行一次，保留结果');
      if (outcome === 'rejected') {
        await expect(send(page)).toBeEnabled();
        await page.evaluate(() => { window.homeMedia.holdMessage = false; window.homeMedia.messageMode = 'success'; });
        await send(page).click();
        await expect(page.getByTestId('conversation')).toContainText('ses-1');
        expect(await writes(page, '/api/sessions')).toHaveLength(1);
        expect(await writes(page, '/messages')).toHaveLength(2);
      } else {
        await expect(send(page)).toBeDisabled();
        await expect(page.getByRole('link', { name: en.newSession.inspectSession })).toBeVisible();
        await settings(page);
        await back(page);
        await expect(send(page)).toBeDisabled();
        await page.keyboard.press('Escape');
        await page.getByRole('button', { name: 'Open new session' }).click();
        await expect(draft(page)).toHaveValue('');
        await expect(page.getByRole('link', { name: en.newSession.inspectSession })).toHaveCount(0);
        await draft(page).fill('明确新会话');
        await page.evaluate(() => { window.homeMedia.holdMessage = false; window.homeMedia.messageMode = 'success'; });
        await send(page).click();
        await expect(page.getByTestId('conversation')).toContainText('ses-2');
      }
    }
  });
}

test('create completing under Settings retains its scope and waits for explicit send before POST', async ({ page }) => {
  await open(page);
  await draft(page).fill('创建后暂停');
  await page.evaluate(() => { window.homeMedia.holdCreate = true; });
  await send(page).click();
  await expect.poll(async () => (await writes(page, '/api/sessions')).length).toBe(1);
  await settings(page);
  await page.evaluate(() => window.homeMedia.releaseCreate());
  await back(page);
  await expect(draft(page)).toHaveValue('创建后暂停');
  await expect(send(page)).toBeEnabled();
  expect(await writes(page, '/messages')).toHaveLength(0);
  await send(page).click();
  await expect(page.getByTestId('conversation')).toContainText('ses-1');
  expect(await writes(page, '/api/sessions')).toHaveLength(1);
});

for (const timing of ['pending', 'completed'] as const) test(`actual close discards ${timing} suspended send without letting its old Composer overwrite a new draft`, async ({ page }) => {
  await open(page);
  await draft(page).fill('旧的发送');
  await page.evaluate(() => { window.homeMedia.holdMessage = true; });
  await send(page).click();
  await expect.poll(async () => (await writes(page, '/messages')).length).toBe(1);
  await settings(page);
  if (timing === 'completed') {
    await page.evaluate(() => window.homeMedia.releaseMessage());
    await expect.poll(() => page.evaluate(() => window.homeMedia.messageCompletions)).toBe(1);
  }
  await page.getByRole('button', { name: 'Discard suspended sheet' }).click();
  await back(page);
  await page.getByRole('button', { name: 'Open new session' }).click();
  await expect(draft(page)).toHaveValue('');
  await draft(page).fill('新草稿不能被旧回调覆盖');
  if (timing === 'pending') {
    await page.evaluate(() => { window.homeMedia.messageMode = 'unknown'; window.homeMedia.releaseMessage(); });
    await expect.poll(() => page.evaluate(() => window.homeMedia.messageCompletions)).toBe(1);
  }
  await expect(draft(page)).toHaveValue('新草稿不能被旧回调覆盖');
  await expect(page.getByRole('link', { name: en.newSession.inspectSession })).toHaveCount(0);
  await expect(send(page)).toBeEnabled();
});
