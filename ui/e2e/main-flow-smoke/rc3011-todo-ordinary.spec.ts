/** Row 5 of the stable: a to-do in an ordinary chat, by the owner and a manager, and nothing of it for a viewer. */
import { stubVoiceWorklet } from '../support/browserTest';
import path from 'node:path';

import { expect, test, type Browser, type BrowserContext, type Page } from '@playwright/test';

import { installBrowserLoopbackGuard, type EgressViolation } from './harnessClient';
import { attachIssueTracker, gotoWithRetry, saveShot, setUiLanguage, signInPage, type PageIssueLog } from './rc34Row7Client';
import { Rc36Row9ManagedHarness } from './rc36Row9Client';
import fs from 'node:fs/promises';

type Seed = {
  ordinary_chat_id: string; ordinary_chat_title: string; ordinary_msg_id: string;
  main_chat_id: string; main_msg_id: string; runtime_info: { version: string; vibe_file: string };
};
const WORDS = '关键选区片段';
/** The line of the whole message, which holds those words too: a row is asked for by its whole line. */
const WHOLE = '这是一条用于测试普通对话待办的回答，其中包含关键选区片段可供划词加入待办';
const DESKTOP = { width: 1280, height: 800 };
const issueLog = (): PageIssueLog => ({ consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 });

test('RC11 #7260 to-do in an ordinary chat: owner, manager, viewer', async ({ browser }, info) => {
  test.setTimeout(420_000);
  const engine = info.project.name;
  const out = path.resolve(process.cwd(), 'e2e/.artifacts/ftm-reports', `Todo7260-${engine}`);
  await fs.mkdir(out, { recursive: true });
  const harness = new Rc36Row9ManagedHarness<Seed>();
  const steps: string[] = [];
  const seen: Record<string, unknown> = {};
  const egress: EgressViolation[] = [];
  const issues = { owner: issueLog(), manager: issueLog(), viewer: issueLog() };
  let fault: string | null = null;
  let open: Page | null = null;

  const enter = async (b: Browser, origin: string, who: keyof typeof issues, engineName: string): Promise<[BrowserContext, Page]> => {
    if (who !== 'owner') {
      const role = who === 'manager' ? 'member' : 'viewer';
      await harness.controlPost('/__control/idp-role', { role, sub: `row5-${role}-sub`, email: `row5-${role}@example.test` });
    }
    const context = await b.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP, locale: 'zh-CN' });
    await stubVoiceWorklet(context);
    egress.push(...(await installBrowserLoopbackGuard(context)));
    const page = await context.newPage();
    attachIssueTracker(page, issues[who]);
    await signInPage(page, origin);
    await setUiLanguage(page, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);
    seen[`${who} engine`] = engineName;
    open = page;
    return [context, page];
  };
  const step = async (name: string, work: () => Promise<void>) => { await work(); steps.push(name); };

  try {
    const ready = await harness.start('rc3011_todo' as never);
    const origin = ready.instances.a.origin;
    const seed = ready.seed_meta;
    seen.runtime = seed.runtime_info;
    expect(seed.runtime_info.version).toBe(process.env.TARGET_VERSION);

    // The next step loads a page anew, which would cut a change that is still on its way.
    const kept = async (page: Page, press: () => Promise<void>) => {
      const answer = page.waitForResponse((res) => res.request().method() === 'PUT' && /\/todo$/.test(new URL(res.url()).pathname), { timeout: 12_000 });
      await press();
      expect((await answer).status()).toBe(200);
    };
    const row = (page: Page, id: string) => page.locator(`main [data-message-id="${id}"]`).first();
    const mark = (page: Page, id: string) => row(page, id).locator('[data-todo-mark]');
    const chat = async (page: Page, id: string, message: string) => {
      await gotoWithRetry(page, `${origin}/chat/${id}`);
      await expect(row(page, message)).toBeVisible({ timeout: 20_000 });
    };
    const list = async (page: Page) => {
      await gotoWithRetry(page, `${origin}/inbox`);
      await page.locator('[data-inbox-filter="todo"]').first().click();
      await expect(page.locator('[data-todo-tab]')).toBeVisible({ timeout: 15_000 });
    };
    const rows = (page: Page) => page.locator('[data-todo-tab] [data-todo]:not([data-flip-ghost] *)');
    const bar = async (page: Page, message: string, says: '待办' | '划掉') => {
      await row(page, message).locator('[data-message-bubble]').first().click();
      const button = page.locator('[data-message-bar] [data-bar-todo]').first();
      await expect(button).toHaveText(says, { timeout: 8_000 });
      await saveShot(page, out, `${steps.length}-bar-${says === '待办' ? 'add' : 'strike'}.png`);
      await kept(page, () => button.click());
      await expect(page.locator('[data-message-bar]')).toHaveCount(0, { timeout: 6_000 });
    };
    const strikeInList = async (page: Page, words: string) => {
      const target = rows(page).filter({ has: page.getByText(words, { exact: true }) }).first();
      await target.hover();
      await kept(page, () => target.locator('[data-todo-cross]').first().click());
      await expect(rows(page).filter({ has: page.getByText(words, { exact: true }) })).toHaveCount(0, { timeout: 10_000 });
    };
    const putBack = async (page: Page, words: string) => {
      const fold = page.locator('[data-folded="crossed"] > button').first();
      if ((await fold.getAttribute('aria-expanded')) !== 'true') await fold.click();
      const gone = page.locator('[data-crossed]').filter({ has: page.getByText(words, { exact: true }) }).first();
      await expect(gone).toBeVisible({ timeout: 8_000 });
      await kept(page, () => gone.locator('[data-put-back]').click());
      await expect(rows(page).filter({ has: page.getByText(words, { exact: true }) })).toHaveCount(1, { timeout: 10_000 });
    };

    const [ownerContext, owner] = await enter(browser, origin, 'owner', engine);
    const { ordinary_chat_id: room, ordinary_msg_id: said, ordinary_chat_title: title } = seed;

    await step('a: the bar of an ordinary chat puts it on the list', async () => {
      await chat(owner, room, said);
      await expect(mark(owner, said)).toHaveCount(0);
      await bar(owner, said, '待办');
      await expect(mark(owner, said)).toBeVisible({ timeout: 8_000 });
      await saveShot(owner, out, 'a-marked.png');
      await list(owner);
      await expect(rows(owner)).toHaveCount(1);
      await expect(rows(owner).first()).toContainText(title);
      await expect(rows(owner).first().locator('img[src*="mascot"], [data-bot-avatar]')).toHaveCount(0);
      seen['a row'] = await rows(owner).first().innerText();
      await saveShot(owner, out, 'a-list.png');
    });
    await step('b: after a reload it leads to its message', async () => {
      // The test proxy drops a connection now and then, as gotoWithRetry knows: once more then, and only then.
      await owner.reload({ waitUntil: 'domcontentloaded' }).catch((err: Error) => {
        if (!/ERR_TOO_MANY_RETRIES|ERR_CONNECTION/.test(err.message)) throw err;
        return owner.reload({ waitUntil: 'domcontentloaded' });
      });
      await owner.locator('[data-inbox-filter="todo"]').first().click();
      await expect(rows(owner)).toHaveCount(1, { timeout: 15_000 });
      await rows(owner).first().click();
      await owner.waitForURL((url) => url.pathname === `/chat/${room}`, { timeout: 12_000 });
      await expect(row(owner, said)).toBeInViewport({ timeout: 12_000 });
      await expect(mark(owner, said)).toBeVisible({ timeout: 12_000 });
      await saveShot(owner, out, 'b-jumped.png');
    });
    await step('c: chosen words are a second one', async () => {
      await chat(owner, room, said);
      await owner.waitForTimeout(600);
      const at = await owner.evaluate(({ id, words }) => {
        const bubble = document.querySelector(`main [data-message-id="${id}"] [data-message-bubble]`)!;
        const walk = document.createTreeWalker(bubble, NodeFilter.SHOW_TEXT);
        for (let node = walk.nextNode(); node; node = walk.nextNode()) {
          const from = (node.textContent ?? '').indexOf(words);
          if (from < 0) continue;
          const range = document.createRange();
          range.setStart(node, from);
          range.setEnd(node, from + words.length);
          const box = range.getClientRects()[0];
          return { x1: box.left + 1, x2: box.right - 1, y: box.top + box.height / 2 };
        }
        return null;
      }, { id: said, words: WORDS });
      expect(at).not.toBeNull();
      await owner.mouse.move(at!.x1, at!.y);
      await owner.mouse.down();
      await owner.mouse.move(at!.x2, at!.y, { steps: 10 });
      await owner.mouse.up();
      const button = owner.locator('[data-selection-todo]').first();
      await expect(button).toBeVisible({ timeout: 8_000 });
      await saveShot(owner, out, 'c-words.png');
      await kept(owner, () => button.click());
      await list(owner);
      await expect(rows(owner)).toHaveCount(2, { timeout: 10_000 });
      seen['c rows'] = await rows(owner).allInnerTexts();
      expect((seen['c rows'] as string[]).some((text) => text.includes(WORDS) && !text.includes('这是一条'))).toBe(true);
      await saveShot(owner, out, 'c-list.png');
    });
    await step('d: struck in the bar and in the list, and one put back', async () => {
      await strikeInList(owner, WORDS);
      await saveShot(owner, out, 'd-struck-in-list.png');
      await chat(owner, room, said);
      await expect(mark(owner, said)).toBeVisible({ timeout: 10_000 });
      await bar(owner, said, '划掉');
      await expect(mark(owner, said)).toHaveCount(0, { timeout: 8_000 });
      await list(owner);
      await expect(rows(owner)).toHaveCount(0);
      await putBack(owner, WHOLE);
      await saveShot(owner, out, 'd-put-back.png');
      await chat(owner, room, said);
      await expect(mark(owner, said)).toBeVisible({ timeout: 10_000 });
    });
    await step('e: the partner\'s main chat as before', async () => {
      await chat(owner, seed.main_chat_id, seed.main_msg_id);
      await bar(owner, seed.main_msg_id, '待办');
      await expect(mark(owner, seed.main_msg_id)).toBeVisible({ timeout: 8_000 });
      await list(owner);
      await expect(rows(owner)).toHaveCount(2);
      await saveShot(owner, out, 'e-both.png');
    });

    const [managerContext, manager] = await enter(browser, origin, 'manager', engine);
    await step('f: a manager strikes, puts back and adds', async () => {
      await chat(manager, room, said);
      await expect(mark(manager, said)).toBeVisible({ timeout: 10_000 });
      await bar(manager, said, '划掉');
      await expect(mark(manager, said)).toHaveCount(0, { timeout: 8_000 });
      await expect(mark(owner, said)).toHaveCount(0, { timeout: 12_000 });
      await bar(manager, said, '待办');
      await expect(mark(manager, said)).toBeVisible({ timeout: 8_000 });
      await list(manager);
      await strikeInList(manager, WHOLE);
      await putBack(manager, WHOLE);
      await saveShot(manager, out, 'f-manager.png');
      await chat(manager, room, said);
      await expect(mark(manager, said)).toBeVisible({ timeout: 10_000 });
      seen['manager role'] = await manager.evaluate(async () => (await (await fetch('/api/auth/session').catch(() => fetch('/api/session'))).text()).slice(0, 300)).catch(() => 'not read');
    });

    const [viewerContext, viewer] = await enter(browser, origin, 'viewer', engine);
    await step('g: a viewer has nothing of it while both wait', async () => {
      await chat(viewer, seed.main_chat_id, seed.main_msg_id);
      await viewer.waitForTimeout(1_200);
      await expect(mark(viewer, seed.main_msg_id)).toHaveCount(0);
      await row(viewer, seed.main_msg_id).locator('[data-message-bubble]').first().click();
      await expect(viewer.locator('[data-message-bar]')).toBeVisible({ timeout: 8_000 });
      await expect(viewer.locator('[data-bar-todo]')).toHaveCount(0);
      await saveShot(viewer, out, 'g-viewer-main.png');
      await gotoWithRetry(viewer, `${origin}/chat/${room}`);
      const reads = await row(viewer, said).waitFor({ state: 'visible', timeout: 8_000 }).then(() => true, () => false);
      seen['viewer reads the ordinary chat'] = reads;
      await saveShot(viewer, out, 'g-viewer-ordinary.png');
      await expect(viewer.locator('[data-todo-mark]')).toHaveCount(0);
      await gotoWithRetry(viewer, `${origin}/inbox`);
      await expect(viewer.locator('[data-inbox-filter]').first()).toBeVisible({ timeout: 15_000 });
      await viewer.waitForTimeout(800);
      await expect(viewer.locator('[data-inbox-filter="todo"]')).toHaveCount(0);
      await expect(viewer.locator('[data-todo-load-error]')).toHaveCount(0);
      expect(issues.viewer.httpErrors.filter((each) => each.url.includes('/api/todos'))).toEqual([]);
      await saveShot(viewer, out, 'g-viewer-inbox.png');
    });
    await step('nothing broke meanwhile', async () => {
      expect(egress).toEqual([]);
      for (const who of ['owner', 'manager', 'viewer'] as const) {
        expect(issues[who].pageErrors, `${who}: page errors`).toEqual([]);
        expect(issues[who].httpErrors.filter((each) => each.status >= 500), `${who}: 5xx`).toEqual([]);
      }
      expect(issues.owner.httpErrors.filter((each) => each.url.includes('/todo')), 'owner: to-do requests').toEqual([]);
      expect(issues.manager.httpErrors.filter((each) => each.url.includes('/todo')), 'manager: to-do requests').toEqual([]);
    });
    await Promise.all([ownerContext, managerContext, viewerContext].map((context) => context.close()));
  } catch (err) {
    fault = err instanceof Error ? err.message : String(err);
    if (open) await saveShot(open, out, 'fault.png').catch(() => {});
    throw err;
  } finally {
    await fs.writeFile(path.join(out, 'report-rc3011-todo.json'), JSON.stringify({ engine, fault, steps, seen, issues, egress }, null, 2), 'utf-8');
    await harness.stop();
  }
});
