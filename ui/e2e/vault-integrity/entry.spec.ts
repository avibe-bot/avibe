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

// A secret's name and its field names are as long as their writer made them: on the approval they
// break onto more lines, and never run under a neighbour or past the dialog's edge.
const longName = 'ANALYTICS_PRODUCTION_REPORTING_DATABASE_CONNECTION_FOR_THE_NIGHTLY_WAREHOUSE_EXPORT_JOB';
const longField = 'read_only_replica_connection_url_for_the_nightly_warehouse_export';
const shortName = 'DEPLOY_LOGIN';
const fieldsRequest = (members: { name: string; default_field: string; fields: string[] }[], selector: 'env' | 'env_from' = 'env') => {
  const names = members.map((member) => member.name);
  return {
    ...access, secret_name: names.length === 1 ? names[0] : null,
    card: {
      request_type: 'access', protection: 'protected', secret_names: names, protected_secret_names: names, source_selector: { [selector]: names },
      grant_options: [{
        grant_id: 'fixture-grant', member_snapshot: names, member_fields: members,
        unlock_material: names.map((name) => ({ name, envelope: { ciphertext: 'invalid', nonce: 'invalid', wrap_meta: '{}' } })),
      }],
    },
  };
};
const longMember = { name: longName, default_field: 'migrate_url', fields: ['migrate_url', longField] };
for (const [label, current, shown] of [
  ['one secret', fieldsRequest([longMember]), [longName, longField]],
  ['several secrets', fieldsRequest([longMember, { name: shortName, default_field: 'password', fields: ['password', 'username'] }]), [longName, longField, shortName, 'username']],
  ['every field of one secret', fieldsRequest([longMember], 'env_from'), [longName, `All fields · ${longName}`]],
  ['a key pair', { ...sign, card: { ...sign.card, secret_name: longName } }, [longName]],
  ['a TOTP field', {
    ...access, secret_name: longName, delivery: { field: 'totp' },
    card: { request_type: 'access', purpose: 'totp', protection: 'standard', secret_names: [longName], protected_secret_names: [], source_selector: { env: [`${longName}.totp`] } },
  }, [longName, `${longName}.totp`]],
] as const) for (const [device, viewport] of [
  ['phone', { width: 390, height: 844 }],
  ['desktop', { width: 1280, height: 900 }],
] as const) test(`approval of ${label} shows long names in full without overlap on ${device}`, async ({ context, page }) => {
  const origin = 'http://192.0.2.1:5123';
  await harness(context, page, origin, current);
  await page.setViewportSize(viewport);
  await page.goto(`${origin}${fixturePath}?request_id=${current.id}`);
  const dialog = page.getByRole('dialog');
  for (const text of shown) await expect(dialog.getByText(text, { exact: true }).first()).toBeVisible();
  await dialog.evaluate(async (element) => { await Promise.all(element.getAnimations().map((animation) => animation.finished.catch(() => undefined))); });
  await page.screenshot({ path: test.info().outputPath('approval.png') });
  // The painted boxes of every piece of text, so a label that leaves its own column is caught.
  const faults = await dialog.evaluate((element) => {
    const edge = element.getBoundingClientRect();
    const boxes: { node: Node; text: string; rect: DOMRect }[] = [];
    const found: string[] = [];
    const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const text = node.textContent?.trim();
      const parent = node.parentElement!;
      if (!text || parent.closest('.sr-only')) continue;
      const range = document.createRange();
      range.selectNodeContents(node);
      for (const rect of range.getClientRects()) {
        if (rect.left < edge.left || rect.right > edge.right) found.push(`outside: ${text}`);
        for (const other of boxes) {
          const width = Math.min(rect.right, other.rect.right) - Math.max(rect.left, other.rect.left);
          const height = Math.min(rect.bottom, other.rect.bottom) - Math.max(rect.top, other.rect.top);
          if (other.node !== node && width > 1 && height > 4) found.push(`overlap: ${other.text} / ${text}`);
        }
        boxes.push({ node, text, rect });
      }
      if (getComputedStyle(parent).overflowX === 'hidden' && parent.scrollWidth > parent.clientWidth) found.push(`cut: ${text}`);
    }
    return [...new Set(found)];
  });
  expect(faults).toEqual([]);
});

// 1Password approval card: a 60-letter unbroken vault name wraps at phone width without cutting or
// running off the dialog edge, and still stands before the entry title (single & multi-secret).
const longOpVault = 'OnePasswordLongVaultNameForPhoneWidthApprovalWrappingCheckXY';
const opTitle = 'GitHub Production';
const opApprovalRequest = (members: { name: string; default_field: string; fields: string[]; onepassword?: { title: string; vault_title: string } }[]) => {
  const names = members.map((member) => member.name);
  return {
    ...access,
    id: `fixture-op-${names.length}`,
    secret_name: names.length === 1 ? names[0] : null,
    card: {
      request_type: 'access',
      protection: 'standard',
      secret_names: names,
      protected_secret_names: [],
      source_selector: { env: names },
      grant_options: [{
        grant_id: 'fixture-op-grant',
        member_snapshot: names,
        member_fields: members,
      }],
    },
  };
};

for (const [label, current] of [
  ['one 1Password secret', opApprovalRequest([{ name: 'TAOBAO_COM', default_field: 'password', fields: ['username', 'password'], onepassword: { title: opTitle, vault_title: longOpVault } }])],
  ['several secrets including 1Password', opApprovalRequest([
    { name: 'OPENAI_API_KEY', default_field: 'value', fields: ['value'] },
    { name: 'TAOBAO_COM', default_field: 'password', fields: ['username', 'password'], onepassword: { title: opTitle, vault_title: longOpVault } },
  ])],
] as const) test(`approval of ${label} wraps a 60-letter vault name at phone width without cutting`, async ({ context, page }) => {
  expect(longOpVault).toHaveLength(60);
  const origin = 'http://192.0.2.1:5123';
  const observed = await harness(context, page, origin, current);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(`${origin}${fixturePath}?lang=en&request_id=${current.id}`);
  const dialog = page.getByRole('dialog');
  await expect(dialog.getByText(longOpVault, { exact: true })).toBeVisible();
  await expect(dialog.getByText(opTitle, { exact: true })).toBeVisible();
  await dialog.evaluate(async (element) => { await Promise.all(element.getAnimations().map((animation) => animation.finished.catch(() => undefined))); });

  const check = await dialog.evaluate((element, expectedVault) => {
    const edge = element.getBoundingClientRect();
    const bdis = Array.from(element.querySelectorAll('bdi'));
    const vaultBdi = bdis.find((node) => node.textContent === expectedVault);
    const titleBdi = bdis.find((node) => node !== vaultBdi);
    const faults: string[] = [];
    if (!vaultBdi) faults.push('missing-vault-bdi');
    if (!titleBdi) faults.push('missing-title-bdi');
    if (vaultBdi && titleBdi && !(vaultBdi.compareDocumentPosition(titleBdi) & Node.DOCUMENT_POSITION_FOLLOWING)) {
      faults.push('vault-not-before-title');
    }
    if (element.scrollWidth > element.clientWidth + 1) {
      faults.push(`dialog-overflow:${element.scrollWidth}>${element.clientWidth}`);
    }
    const boxes: { node: Node; text: string; rect: DOMRect }[] = [];
    const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const text = node.textContent?.trim();
      const parent = node.parentElement!;
      if (!text || parent.closest('.sr-only')) continue;
      const range = document.createRange();
      range.selectNodeContents(node);
      for (const rect of range.getClientRects()) {
        if (rect.left < edge.left - 0.5 || rect.right > edge.right + 0.5) faults.push(`outside: ${text}`);
        for (const other of boxes) {
          const width = Math.min(rect.right, other.rect.right) - Math.max(rect.left, other.rect.left);
          const height = Math.min(rect.bottom, other.rect.bottom) - Math.max(rect.top, other.rect.top);
          if (other.node !== node && width > 1 && height > 4) faults.push(`overlap: ${other.text} / ${text}`);
        }
        boxes.push({ node, text, rect });
      }
      if (getComputedStyle(parent).overflowX === 'hidden' && parent.scrollWidth > parent.clientWidth) {
        faults.push(`cut: ${text}`);
      }
    }
    const vaultLines = vaultBdi ? Array.from(vaultBdi.getClientRects()).length : 0;
    return { faults: [...new Set(faults)], vaultLines };
  }, longOpVault);

  expect(check.faults).toEqual([]);
  expect(check.vaultLines).toBeGreaterThan(1);
  expect(observed.errors).toEqual([]);
  await context.unrouteAll({ behavior: 'ignoreErrors' });
});

// Chat request card (`VaultRequestCard`): a 60-letter unbroken vault name wraps inside the card at
// phone width without cutting or overflowing, both for one secret and for several secrets (+1).
for (const [label, current] of [
  ['one 1Password secret', opApprovalRequest([{ name: 'TAOBAO_COM', default_field: 'password', fields: ['username', 'password'], onepassword: { title: opTitle, vault_title: longOpVault } }])],
  ['several secrets including 1Password', opApprovalRequest([
    { name: 'TAOBAO_COM', default_field: 'password', fields: ['username', 'password'], onepassword: { title: opTitle, vault_title: longOpVault } },
    { name: 'OPENAI_API_KEY', default_field: 'value', fields: ['value'] },
  ])],
] as const) test(`request card in chat of ${label} wraps a 60-letter vault name at phone width without cutting`, async ({ context, page }) => {
  expect(longOpVault).toHaveLength(60);
  const origin = 'http://192.0.2.1:5123';
  const observed = await harness(context, page, origin, current);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(`${origin}${fixturePath}?lang=en&surface=request-card`);
  const card = page.getByTestId('request-card-host').locator('> div').first();
  await expect(card.getByText(longOpVault, { exact: true })).toBeVisible();
  await expect(card.getByText(opTitle, { exact: true })).toBeVisible();
  if ((current.card.secret_names?.length ?? 0) > 1) {
    await expect(card.getByText(`+${current.card.secret_names!.length - 1}`, { exact: true })).toBeVisible();
  }

  const check = await card.evaluate((element, expectedVault) => {
    const edge = element.getBoundingClientRect();
    const bdis = Array.from(element.querySelectorAll('bdi'));
    const vaultBdi = bdis.find((node) => node.textContent === expectedVault);
    const titleBdi = bdis.find((node) => node !== vaultBdi);
    const faults: string[] = [];
    if (!vaultBdi) faults.push('missing-vault-bdi');
    if (!titleBdi) faults.push('missing-title-bdi');
    if (vaultBdi && titleBdi && !(vaultBdi.compareDocumentPosition(titleBdi) & Node.DOCUMENT_POSITION_FOLLOWING)) {
      faults.push('vault-not-before-title');
    }
    if (element.scrollWidth > element.clientWidth + 1) {
      faults.push(`card-overflow:${element.scrollWidth}>${element.clientWidth}`);
    }
    const boxes: { node: Node; text: string; rect: DOMRect }[] = [];
    const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const text = node.textContent?.trim();
      const parent = node.parentElement!;
      if (!text || parent.closest('.sr-only')) continue;
      const range = document.createRange();
      range.selectNodeContents(node);
      for (const rect of range.getClientRects()) {
        if (rect.left < edge.left - 0.5 || rect.right > edge.right + 0.5) faults.push(`outside: ${text}`);
        for (const other of boxes) {
          const width = Math.min(rect.right, other.rect.right) - Math.max(rect.left, other.rect.left);
          const height = Math.min(rect.bottom, other.rect.bottom) - Math.max(rect.top, other.rect.top);
          if (other.node !== node && width > 1 && height > 4) faults.push(`overlap: ${other.text} / ${text}`);
        }
        boxes.push({ node, text, rect });
      }
      if (getComputedStyle(parent).overflowX === 'hidden' && parent.scrollWidth > parent.clientWidth) {
        faults.push(`cut: ${text}`);
      }
    }
    const vaultLines = vaultBdi ? Array.from(vaultBdi.getClientRects()).length : 0;
    return { faults: [...new Set(faults)], vaultLines };
  }, longOpVault);

  expect(check.faults).toEqual([]);
  expect(check.vaultLines).toBeGreaterThan(1);
  expect(observed.errors).toEqual([]);
  await context.unrouteAll({ behavior: 'ignoreErrors' });
});
