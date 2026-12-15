import { execFileSync } from 'node:child_process';
import { mkdir, mkdtemp, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import type { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium, expect, test, type BrowserContext, type Page } from '@playwright/test';
import { fixtureKey, type FixtureInstance } from '../lib/controller';
import type { Instance, Offer } from '../lib/popup-state';

const rootDir = fileURLToPath(new URL('../', import.meta.url));
const extension = join(rootDir, '.output/fixture/chrome-mv3');
const home: Instance = { id: 'home', name: 'Home', origin: 'https://home.example.test', kind: 'personal' };
const studio: Instance = { id: 'studio', name: 'Studio', origin: 'https://studio.example.test', kind: 'organization' };
const newInstance: Instance = { id: 'new', name: 'North Office', origin: 'https://north.example.test', kind: 'organization' };

async function pages() {
  const server = createServer((request, response) => {
    const title = request.url === '/child' ? 'Related record' : request.url === '/outside' ? 'Outside the group' : 'Example invoice';
    response.setHeader('Content-Type', 'text/html; charset=utf-8');
    response.end(`<title>${title}</title><h1>${title}</h1><a href="/child" target="_blank" rel="opener">Open related record</a>`);
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  return {
    origin: `http://127.0.0.1:${(server.address() as AddressInfo).port}`,
    close: () => new Promise<void>((resolve) => server.close(() => resolve())),
  };
}

// Playwright requires the fixture parameter to be destructured, even for a manually launched browser.
// oxlint-disable-next-line eslint/no-empty-pattern
test('the popup connects selected fixtures and hands over only the approved tab group', async ({}, info) => {
  const temporary = await mkdtemp(join(tmpdir(), 'avibe-browser-popup-'));
  const site = await pages();
  let browser: BrowserContext | undefined;
  try {
    execFileSync('npm', ['run', 'build'], { cwd: rootDir, stdio: 'inherit', env: {
      ...process.env, AVIBE_POPUP_FIXTURE_ORIGIN: site.origin,
    } });
    browser = await chromium.launchPersistentContext(join(temporary, 'profile'), {
      channel: 'chromium', locale: 'en-US', headless: process.env.AVIBE_BROWSER_HEADED !== '1', colorScheme: 'light', viewport: null,
      args: [`--disable-extensions-except=${extension}`, `--load-extension=${extension}`, '--disable-background-networking', '--disable-sync'],
    });
    const worker = browser.serviceWorkers()[0] ?? await browser.waitForEvent('serviceworker');
    const popupUrl = new URL('popup.html', worker.url()).href;
    const putFixture = (instances: FixtureInstance[], offers: Offer[] = []) => worker.evaluate(async ({ key, instances, offers }) => {
      await chrome.storage.session.set({ [key]: { instances, offers } });
    }, { key: fixtureKey, instances, offers });
    await putFixture([home, { ...studio, identityMismatch: true }]);

    const invoice = browser.pages()[0] ?? await browser.newPage();
    const outside = await browser.newPage();
    await outside.goto(`${site.origin}/outside`);
    await invoice.goto(`${site.origin}/invoice`);
    await invoice.bringToFront();
    const pendingPopup = browser.waitForEvent('page', { timeout: 8_000 });
    // Playwright captures the extension's actual popup document in a Chrome popup window.
    await worker.evaluate(async (url) => { await chrome.windows.create({ url, type: 'popup', width: 380, height: 610 }); }, popupUrl);
    const popup = await pendingPopup;
    await popup.waitForURL(popupUrl);

    const evidence = async (page: Page, name: string) => {
      const output = info.outputPath(`${name}.png`);
      await mkdir(info.outputDir, { recursive: true });
      await page.screenshot({ path: output, fullPage: true });
      await info.attach(name, { path: output, contentType: 'image/png' });
    };
    await expect(popup.getByRole('button', { name: 'Sign in to Avibe' })).toBeEnabled();
    await evidence(popup, '01-sign-in');
    await popup.getByRole('button', { name: 'Sign in to Avibe' }).click();
    const idleHeading = popup.getByRole('heading', { name: 'No Agent is asking for a tab' });
    const disconnectedHeading = popup.getByRole('heading', { name: 'No instance connected' });
    await expect(popup.getByRole('heading', { name: 'Connect this browser to' })).toBeVisible();
    await expect(disconnectedHeading).toHaveCount(0);
    await expect(popup.getByRole('checkbox', { name: 'Home' })).toBeChecked();
    const studioChoice = popup.getByRole('checkbox', { name: 'Studio' });
    await expect(studioChoice).toBeChecked();
    await studioChoice.click();
    await expect(popup.getByRole('button', { name: 'Connect selected (1)' })).toBeEnabled();
    await studioChoice.click();
    await evidence(popup, '02-confirm-instances');
    await popup.getByRole('button', { name: 'Connect selected (2)' }).click();
    await expect(popup.getByText('Connected', { exact: true })).toHaveCount(1);
    await expect(popup.getByRole('heading', { name: '1 connected, 1 not connected' })).toBeVisible();
    await expect(popup.getByText('The instance’s identity could not be verified.')).toBeVisible();
    await evidence(popup, '03-partial-connection');
    await putFixture([home, studio, newInstance]);
    await expect(popup.getByText(newInstance.origin)).toBeVisible();
    await expect(popup.getByRole('button', { name: 'Connect', exact: true })).toHaveCount(1);
    await expect(popup.getByText('Connected', { exact: true })).toHaveCount(1);
    await popup.getByRole('button', { name: 'Retry' }).click();
    await expect(popup.getByText('Connected', { exact: true })).toHaveCount(2);

    const offer = (requestId: string, instance: Instance, title: string, expiresAt = Math.floor(Date.now() / 1000) + 120): Offer => ({
      requestId, instanceId: instance.id, instanceName: instance.name, origin: instance.origin, expiresAt,
      chatTitle: title, agentName: 'Avibe Agent',
    });
    const homeOffer = offer('home-invoice', home, 'Check the invoice');
    const studioOffer = offer('studio-research', studio, 'Review the notes');
    await putFixture([home, studio, newInstance], [homeOffer, studioOffer, offer('expired', home, 'Expired request', 1),
      offer('unconfirmed', newInstance, 'Unconfirmed instance')]);
    await expect(popup.getByText('Check the invoice')).toBeVisible();
    await expect(idleHeading).toHaveCount(0);
    await expect(popup.getByText('Review the notes')).toBeVisible();
    await expect(popup.getByText('Expired request')).toHaveCount(0);
    await expect(popup.getByText('Unconfirmed instance')).toHaveCount(0);
    await expect(popup.getByText('Example invoice')).toBeVisible();
    const groupIds = () => worker.evaluate(async () => (await chrome.tabGroups.query({ title: 'Avibe' })).map((group) => group.id));
    expect(await groupIds()).toEqual([]);
    await evidence(popup, '04-handover-request');
    await popup.getByRole('button', { name: 'Hand over this tab' }).first().click();
    await expect(popup.getByText('Handed over', { exact: true })).toBeVisible();
    await expect(idleHeading).toHaveCount(0);
    await expect(popup.getByRole('button', { name: 'Hand over this tab' })).toBeDisabled();
    const [groupId] = await groupIds();
    expect(groupId).toBeDefined();

    const childPage = browser.waitForEvent('page');
    await invoice.getByRole('link', { name: 'Open related record' }).click();
    const child = await childPage;
    await expect(popup.getByText('Related record')).toBeVisible();
    await expect(popup.getByText('Outside the group')).toHaveCount(0);
    await evidence(popup, '05-active-tabs');
    await worker.evaluate(async ({ groupId, url }) => {
      const [tab] = await chrome.tabs.query({ url });
      if (tab?.id === undefined || groupId === undefined) throw new Error('Missing test tab or group');
      await chrome.tabs.group({ groupId, tabIds: tab.id });
    }, { groupId, url: `${site.origin}/outside` });
    await expect(popup.getByText('Outside the group')).toBeVisible();
    await worker.evaluate(async (url) => {
      const [tab] = await chrome.tabs.query({ url });
      if (tab?.id === undefined) throw new Error('Missing test tab');
      await chrome.tabs.ungroup(tab.id);
    }, `${site.origin}/outside`);
    await expect(popup.getByText('Outside the group')).toHaveCount(0);

    const devtools = await browser.newCDPSession(popup);
    const { targetInfos } = await devtools.send('Target.getTargets');
    const targetWorker = targetInfos.find((target) => target.type === 'service_worker' && target.url === worker.url());
    expect(targetWorker).toBeDefined();
    expect((await devtools.send('Target.closeTarget', { targetId: targetWorker!.targetId })).success).toBe(true);
    await expect.poll(async () => (await devtools.send('Target.getTargets')).targetInfos.some(
      (target) => target.targetId === targetWorker!.targetId,
    )).toBe(false);
    await devtools.detach();
    await popup.reload();
    await expect(popup.getByText('Handed over', { exact: true })).toBeVisible();
    await expect(popup.getByText('Related record')).toBeVisible();

    await popup.getByRole('button', { name: 'Take back' }).click();
    await expect(popup.getByRole('heading', { name: 'Taken back' })).toBeVisible();
    await expect(popup.getByText('Tabs the Agent has')).toHaveCount(0);
    await evidence(popup, '06-taken-back');
    await expect(invoice.locator('h1')).toHaveText('Example invoice');
    await expect(child.locator('h1')).toHaveText('Related record');

    await popup.addInitScript(() => Object.defineProperty(navigator, 'language', { get: () => 'zh-CN' }));
    await popup.reload();
    await expect(popup.locator('html')).toHaveAttribute('lang', 'zh');
    await expect(popup.getByRole('heading', { name: '已收回' })).toBeVisible();
  } finally {
    await browser?.close();
    await site.close();
    await rm(temporary, { recursive: true, force: true });
  }
});
