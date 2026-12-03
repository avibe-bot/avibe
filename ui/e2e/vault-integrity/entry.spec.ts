// AUTH-SETUP-137: intercepted synthetic addresses, real Vault consumers and entry gate.
// Save-blur cases prove data persistence through real blur-during-Save without
// relying on pixel-coordinate assertions (nightly pixel stability lives in
// entry-save-layout.spec.ts).
import { test, expect } from '@playwright/test';
import en from '../../src/i18n/en.json' with { type: 'json' };
import zh from '../../src/i18n/zh.json' with { type: 'json' };
import {
  access,
  expectSingleDocumentJourney,
  fixturePath,
  harness,
  installTimeline,
  registerSaveBlurTests,
  registerTimelineCleanup,
  secret,
  sign,
  standardSign,
} from './entrySupport';

registerTimelineCleanup();

// One pending request must survive Settings and return still blocked, then be denied.
for (const [origin, language, current] of [
  ['http://192.0.2.1:5123', 'zh', access],
  ['https://custom.example', 'en', sign],
  ['https://demo.avibe.bot:8443', 'en', access],
] as const) test(`early ${language} approval notice at ${origin}; deny and navigation remain usable`, async ({ context, page }) => {
  const copy = language === 'zh' ? zh : en;
  const observed = await harness(context, page, origin, current);
  await page.setViewportSize({ width: 390, height: 844 });
  const url = `${origin}${fixturePath}?lang=${language}&request_id=${current.id}`;
  await page.goto(url);
  const dialog = page.getByRole('dialog');
  const assertBlockedRequest = async () => {
    await expect(dialog.getByText(copy.vaults.entry.addressTitle)).toBeVisible();
    await expect(dialog.getByText(current.request_type === 'sign' ? 'PUBLIC_TEST_KEY' : secret.name, { exact: true }).first()).toBeVisible();
    if (current.request_type === 'sign') await expect(dialog.getByText('00'.repeat(32), { exact: true })).toBeVisible();
    await expect(dialog.getByRole('button', { name: current.request_type === 'sign' ? copy.vaults.approval.sign : copy.vaults.approval.approve, exact: true })).toBeDisabled();
    await expect(dialog.locator('.animate-spin')).toHaveCount(0);
    await expect(page.locator('iframe')).toHaveCount(0);
    expect(observed.prohibited).toEqual([]);
    expect(observed.writes).toEqual([]);
    expect(observed.errors).toEqual([]);
    expect(observed.popups).toEqual([]);
  };
  await assertBlockedRequest();
  await dialog.getByText(copy.vaults.entry.addressTitle).scrollIntoViewIfNeeded();
  await dialog.evaluate(async (element) => { await Promise.all(element.getAnimations().map((animation) => animation.finished.catch(() => undefined))); });
  await page.screenshot({ path: test.info().outputPath(`unsupported-${language}.png`) });
  const returnUrl = page.url();
  const documentIdentity = await page.evaluate(() => performance.timeOrigin);
  await page.getByRole('link', { name: copy.vaults.entry.remoteAccess }).click();
  await expect(page).toHaveURL(`${origin}/settings/remote-access`);
  await expect(page.getByRole('heading', { name: 'Remote Access destination fixture' })).toBeVisible();
  expect(await page.evaluate(() => performance.timeOrigin)).toBe(documentIdentity);
  await page.getByRole('button', { name: 'Back to Vaults' }).click();
  await expect(page).toHaveURL(returnUrl);
  expect(await page.evaluate(() => performance.timeOrigin)).toBe(documentIdentity);
  await assertBlockedRequest();
  await dialog.getByRole('button', { name: copy.vaults.approval.deny, exact: true }).click();
  await expect.poll(() => observed.writes).toEqual([`POST /api/vault/requests/${current.id}/deny`]);
  await expect(dialog).toHaveCount(0);
  await expectSingleDocumentJourney(page, observed, url, [`POST /api/vault/requests/${current.id}/deny`]);
});

test('unsupported reveal/edit stops before preparation, but metadata and cancel stay available', async ({ context, page }) => {
  const origin = 'http://192.0.2.1:5123';
  const observed = await harness(context, page, origin);
  const timeline = await installTimeline(context, page, observed.writes);
  const url = `${origin}${fixturePath}?reveal=${secret.name}`;
  await page.goto(url);
  await expect(page.getByRole('menu').getByText(en.vaults.entry.addressTitle)).toBeVisible();
  await expect(page.getByRole('menuitem', { name: en.vaults.reveal.view, exact: true })).toBeDisabled();
  page.setDefaultTimeout(8_000);
  await page.getByRole('menuitem', { name: en.vaults.editSecret }).click();
  expect(observed.errors).toEqual([]);
  const dialog = page.getByRole('dialog');
  await expect(dialog.getByText(en.vaults.entry.addressTitle)).toBeVisible();
  await dialog.getByLabel('Default field name').fill('password');
  await expect(dialog.getByLabel('Default field name')).toHaveValue('password');
  await expect(dialog.getByRole('button', { name: en.vaults.dialog.cancel, exact: true })).toBeEnabled();
  const saveButton = dialog.getByRole('button', { name: en.vaults.dialog.save, exact: true });
  await expect(saveButton).toBeEnabled();
  await expect(dialog.getByText(en.vaults.fields.editHelp)).toBeVisible();
  const saved = [`POST /api/vault/secrets/${secret.name}/fields`, `PATCH /api/vault/secrets/${secret.name}`];
  const fieldWrite = page.waitForResponse((response) => response.request().method() === 'POST' && new URL(response.url()).pathname === `/api/vault/secrets/${secret.name}/fields`);
  const metadataWrite = page.waitForResponse((response) => response.request().method() === 'PATCH' && new URL(response.url()).pathname === `/api/vault/secrets/${secret.name}`);
  timeline.mark('save-click-start');
  await saveButton.click();
  timeline.observeAfterClick();
  await Promise.all([fieldWrite, metadataWrite]);
  expect(observed.writes).toEqual(saved);
  await expect(dialog).toHaveCount(0);
  await expectSingleDocumentJourney(page, observed, url, saved);
});

registerSaveBlurTests({ assertStableY: false });

test('unsupported create preserves Settings return, draft clearing, Standard and cancel', async ({ context, page }) => {
  const origin = 'http://192.0.2.1:5123';
  const observed = await harness(context, page, origin);
  const url = `${origin}${fixturePath}?add=protected`;
  await page.goto(url);
  page.setDefaultTimeout(8_000);
  const dialog = page.getByRole('dialog');
  await expect(dialog.getByText(en.vaults.entry.addressTitle)).toBeVisible();
  await expect(dialog.getByRole('button', { name: en.vaults.dialog.createSecret, exact: true })).toBeDisabled();
  await dialog.getByPlaceholder(en.vaults.dialog.valuePlaceholder).fill('public-fixture-draft');
  await expect(dialog.getByText(en.vaults.entry.draftWarning)).toBeVisible();
  await dialog.getByRole('link', { name: en.vaults.entry.remoteAccess }).click();
  await expect(page.getByRole('heading', { name: 'Remote Access destination fixture' })).toBeVisible();
  expect(new URL(page.url()).search).toBe('');
  await page.getByRole('button', { name: 'Back to Vaults' }).click();
  await expect(dialog.getByPlaceholder(en.vaults.dialog.valuePlaceholder)).toHaveValue('');
  await dialog.getByRole('button', { name: en.vaults.dialog.standardProtection, exact: false }).click();
  await expect(dialog.getByText(en.vaults.entry.addressTitle)).toHaveCount(0);
  await dialog.getByRole('button', { name: en.vaults.dialog.cancel, exact: true }).click();
  await expect(dialog).toHaveCount(0);
  await expectSingleDocumentJourney(page, observed, url);
});

test('supported HTTPS with missing Web Crypto gives browser advice, not a Remote Access enable prompt', async ({ context, page }) => {
  const origin = 'https://fixture.avibe.bot';
  await context.addInitScript(() => Object.defineProperty(crypto, 'subtle', { value: undefined }));
  const observed = await harness(context, page, origin);
  const url = `${origin}${fixturePath}?request_id=${access.id}`;
  await page.goto(url);
  const dialog = page.getByRole('dialog');
  await expect(dialog.getByText(en.vaults.entry.browserTitle)).toBeVisible();
  await expect(dialog.getByText(en.vaults.entry.browserHelp)).toBeVisible();
  await expect(dialog.getByRole('link', { name: en.vaults.entry.remoteAccess })).toHaveCount(0);
  await expect(dialog.getByRole('button', { name: en.vaults.approval.approve, exact: true })).toBeDisabled();
  await expectSingleDocumentJourney(page, observed, url);
});

test('non-owner protected guidance has no Remote Access link', async ({ context, page }) => {
  const origin = 'http://192.0.2.1:5123';
  const observed = await harness(context, page, origin, standardSign);
  const url = `${origin}${fixturePath}?role=member&reveal=${secret.name}`;
  await page.goto(url);
  await expect(page.getByText(en.vaults.entry.memberHelp)).toBeVisible();
  await expect(page.getByRole('link', { name: en.vaults.entry.remoteAccess })).toHaveCount(0);
  await expectSingleDocumentJourney(page, observed, url);
});

test('non-owner standard signing remains on the ordinary API path', async ({ context, page }) => {
  const origin = 'http://192.0.2.1:5123';
  const observed = await harness(context, page, origin, standardSign);
  const url = `${origin}${fixturePath}?role=member&request_id=${standardSign.id}`;
  await page.goto(url);
  await page.getByRole('dialog').getByRole('button', { name: en.vaults.approval.sign, exact: true }).click();
  await expect.poll(() => observed.writes).toEqual(['POST /api/vault/sign']);
  await expectSingleDocumentJourney(page, observed, url, ['POST /api/vault/sign']);
});
