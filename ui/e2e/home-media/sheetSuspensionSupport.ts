import { expect, test, type Page } from '../support/browserTest';
import en from '../../src/i18n/en.json' with { type: 'json' };

export const draft = (page: Page) => page.getByPlaceholder(en.newSession.placeholder);
export const send = (page: Page) => page.getByRole('button', { name: en.chat.compose.send, exact: true });
export const writes = (page: Page, suffix: string) => page.evaluate((suffix) => window.homeMedia.writes.filter((write) => write.path.endsWith(suffix)), suffix);
export async function open(page: Page, query = '') {
  await page.route('**/*', (route) => new URL(route.request().url()).origin === 'http://127.0.0.1:5217' ? route.continue() : route.abort());
  await page.goto(`/e2e/home-media/fixture.html?surface=sheet${query}`);
  await page.getByRole('button', { name: 'Open new session' }).click();
  await expect(draft(page)).toBeEnabled();
}
export async function settings(page: Page, history = false) {
  // A test-owned foreground navigation shortcut models shell/external entry;
  // B has no Settings button inside the real mobile sheet.
  if (history) await page.goForward();
  else await page.keyboard.press('Alt+s');
  await expect(page.getByTestId('settings-foreground')).toBeVisible();
  await expect(page.getByRole('dialog')).toHaveCount(0);
  const input = page.getByRole('textbox', { name: 'Settings value' });
  await input.fill('设置不应被后台抢走');
  await expect(input).toBeFocused();
  await page.keyboard.press('Alt+z');
  await page.keyboard.press('Control+n');
  await page.keyboard.press('Meta+n');
  await expect(input).toBeFocused();
  expect(await page.evaluate(() => document.body.style.pointerEvents)).not.toBe('none');
  await page.keyboard.press('Tab');
  await expect(page.getByRole('button', { name: 'Back to app' })).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(page.getByRole('button', { name: 'Discard suspended sheet' })).toBeFocused();
}
export function registerUnexpectedRequestsAfterEach() {
  test.afterEach(async ({ page }) => {
    expect(await page.evaluate(() => window.homeMedia.unexpectedRequests)).toEqual([]);
  });
}
export const back = (page: Page) => page.getByRole('button', { name: 'Back to app' }).click();
export const picker = (page: Page) => page.getByRole('dialog', { name: en.directoryBrowser.title });
export const manualPath = (page: Page) => page.getByPlaceholder(en.directoryBrowser.editPathPlaceholder);
export const resolvedPath = (page: Page) => picker(page).locator('code');
export const initialDirectory = '/fixture/中文项目';
export async function openProjectPicker(page: Page) {
  await open(page);
  await page.getByRole('button', { name: en.newSession.newProject, exact: true }).click();
  await expect(resolvedPath(page)).toHaveText(initialDirectory);
  await expect(picker(page).getByRole('button', { name: en.directoryBrowser.select, exact: true })).toBeEnabled();
}
export const holdBrowse = (page: Page, path: string) => page.evaluate((path) => { window.homeMedia.heldBrowsePaths.push(path); }, path);
export const pendingBrowse = (page: Page, path: string) => expect.poll(() => page.evaluate((path) => window.homeMedia.pendingBrowses.some((request) => request.path === path), path)).toBe(true);
export const releaseBrowse = (page: Page, path: string) => page.evaluate((path) => {
  const index = window.homeMedia.pendingBrowses.findIndex((request) => request.path === path);
  if (index < 0) throw new Error(`No held browse for ${path}`);
  window.homeMedia.pendingBrowses.splice(index, 1)[0].release();
  window.homeMedia.heldBrowsePaths = window.homeMedia.heldBrowsePaths.filter((held) => held !== path);
}, path);
export const selection = (page: Page) => manualPath(page).evaluate((input: HTMLInputElement) => ({ start: input.selectionStart, end: input.selectionEnd, direction: input.selectionDirection }));
export async function pickFolder(page: Page) {
  await page.getByRole('button', { name: /^另一个项目(?: |$)/ }).click();
  await page.getByRole('button', { name: en.directoryBrowser.select, exact: true }).click();
}
