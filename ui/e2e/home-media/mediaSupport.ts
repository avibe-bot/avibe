import { expect, type Page } from '../support/browserTest';
import en from '../../src/i18n/en.json' with { type: 'json' };

export const file = { name: '发布说明 中文.txt', mimeType: 'text/plain', buffer: Buffer.from('版本内容 ✓') };
const escape = (text: string) => text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
// The composer of a new topic: with speech available its idle placeholder names hold-to-talk, and while a
// tap dictation owns the box it is the plain one.
export const input = (page: Page) => page.getByPlaceholder(
  new RegExp(`^(${escape(en.voice.composer.homePlaceholder)}|${escape(en.newSession.placeholder)})$`),
);
export const send = (page: Page) => page.getByRole('button', { name: en.chat.compose.send, exact: true });
export const writes = (page: Page, suffix: string) => page.evaluate((suffix) => window.homeMedia.writes.filter((write) => write.path.endsWith(suffix)), suffix);
export const attach = async (page: Page) => page.locator('input[type=file]').setInputFiles(file);
export async function open(page: Page, query = '') {
  await page.route('**/*', (route) => {
    const url = new URL(route.request().url());
    if (url.origin !== 'http://127.0.0.1:5217') return route.abort();
    return route.continue();
  });
  await page.goto(`/e2e/home-media/fixture.html${query}`);
  await expect(page.getByRole('button', { name: en.chat.compose.attach })).toBeEnabled();
}
