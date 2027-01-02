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
  test.setTimeout(600_000);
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

    const choose = async (page: Page, id: string, words: string) => {
      await page.waitForTimeout(600);
      const at = await page.evaluate(({ id, words }) => {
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
      }, { id, words });
      expect(at).not.toBeNull();
      await page.mouse.move(at!.x1, at!.y);
      await page.mouse.down();
      await page.mouse.move(at!.x2, at!.y, { steps: 10 });
      await page.mouse.up();
    };
    const putTodo = (page: Page, sid: string, mid: string, body: object) => page.evaluate(async ([url, data]) => {
      const { csrf_token } = await (await fetch('/api/csrf-token')).json();
      const res = await fetch(url as string, { method: 'PUT', headers: { 'Content-Type': 'application/json', 'X-Vibe-CSRF-Token': csrf_token }, body: JSON.stringify(data) });
      return res.status;
    }, [`/api/sessions/${sid}/messages/${mid}/todo`, body] as const);
    const urgent = async (page: Page, sid: string, mid: string) => expect(await putTodo(page, sid, mid, { n: 1, hurry: 'urgent' })).toBe(200);
    const reacted = async (page: Page, press: () => Promise<void>) => {
      const answer = page.waitForResponse((res) => res.request().method() === 'PUT' && /\/reaction$/.test(new URL(res.url()).pathname), { timeout: 12_000 });
      await press();
      expect((await answer).status()).toBe(200);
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
      await owner.reload({ waitUntil: 'domcontentloaded' }).then(() => undefined).catch((err: Error) => {
        if (!/ERR_TOO_MANY_RETRIES|ERR_CONNECTION/.test(err.message)) throw err;
        return owner.waitForTimeout(800).then(() => gotoWithRetry(owner, `${origin}/inbox`));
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
      await choose(owner, said, WORDS);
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

    // #7688: with everything read, the Inbox icon shows the open to-dos, quietly.
    const icon = (page: Page) => page.locator('a[href="/inbox"][aria-label]').first();
    const quiet = (page: Page) => page.locator('[data-inbox-todo-count]');
    const says = async (page: Page) => ({ label: await icon(page).getAttribute('aria-label'), text: (await icon(page).innerText()).trim(), quiet: await quiet(page).count() });
    await step('h: the icon says 2, the Inbox opens on those 2 rows, the peek and the phone say it too', async () => {
      const asked: string[] = [];
      owner.on('request', (req) => { if (/\/api\/todos$/.test(new URL(req.url()).pathname)) asked.push(req.url()); });
      await chat(owner, seed.main_chat_id, seed.main_msg_id);
      await expect(mark(owner, seed.main_msg_id)).toBeVisible({ timeout: 15_000 });
      await owner.waitForTimeout(1_000);
      expect(await says(owner)).toEqual({ label: '收件箱', text: '', quiet: 0 }); // Two wait, and neither is urgent.
      await icon(owner).hover();
      await expect(owner.getByText(/^0 条未读 · \d+ 条全部 · 2 件待办$/)).toBeVisible({ timeout: 8_000 });
      await saveShot(owner, out, 'h-ordinary.png');
      await owner.mouse.move(900, 700);
      await urgent(owner, seed.main_chat_id, seed.main_msg_id);
      await expect(quiet(owner)).toHaveText('1', { timeout: 10_000 });
      await urgent(owner, room, said);
      await expect(quiet(owner)).toHaveText('2', { timeout: 15_000 });
      expect(await says(owner)).toEqual({ label: '收件箱，2 件急的待办', text: '2', quiet: 1 });
      seen['h reads of the to-dos in one page'] = asked.length;
      await saveShot(owner, out, 'h-icon.png');
      await icon(owner).hover();
      await expect(owner.getByText(/^0 条未读 · \d+ 条全部 · 2 件待办$/)).toBeVisible({ timeout: 8_000 });
      await saveShot(owner, out, 'h-peek.png');
      await icon(owner).click();
      await expect(owner.locator('[data-inbox-unread-waiting] [data-todo]:not([data-flip-ghost] *)')).toHaveCount(2, { timeout: 10_000 });
      await owner.mouse.move(900, 700);
      await owner.waitForTimeout(400);
      await saveShot(owner, out, 'h-inbox.png');
      const phoneContext = await browser.newContext({ ignoreHTTPSErrors: true, viewport: { width: 390, height: 844 }, locale: 'zh-CN', storageState: await ownerContext.storageState() });
      await stubVoiceWorklet(phoneContext);
      const phone = await phoneContext.newPage();
      await gotoWithRetry(phone, `${origin}/projects`);
      await expect(phone.locator('[data-nav-todo-count]')).toContainText('2', { timeout: 15_000 });
      seen['h phone tab'] = await phone.locator('a[href="/inbox"]').first().innerText();
      await expect(phone.getByRole('link', { name: '收件箱，2 件急的待办' })).toBeVisible();
      await saveShot(phone, out, 'h-phone.png');
      await phoneContext.close();
    });

    const [managerContext, manager] = await enter(browser, origin, 'manager', engine);
    await step('i: struck, added and marked unread on another device, the owner\'s icon follows without a reload', async () => {
      await chat(owner, seed.main_chat_id, seed.main_msg_id);
      await expect(quiet(owner)).toHaveText('2', { timeout: 15_000 });
      await owner.evaluate(() => { (window as unknown as { sameDocument: boolean }).sameDocument = true; });
      await chat(manager, room, said);
      await bar(manager, said, '划掉');
      await expect(quiet(owner)).toHaveText('1', { timeout: 12_000 });
      await bar(manager, said, '待办');
      await manager.waitForTimeout(1_500);
      await expect(quiet(owner)).toHaveText('1'); // Chosen anew it is an ordinary one.
      await urgent(manager, room, said);
      await expect(quiet(owner)).toHaveText('2', { timeout: 12_000 });

      // Something unread comes while the quiet number stands: its own number, in colour, alone.
      await gotoWithRetry(manager, `${origin}/inbox`);
      await manager.locator('[data-inbox-filter="all"]').first().click();
      const line = manager.locator('[data-inbox-session-id]:not([data-flip-ghost] *)').filter({ hasText: title }).first();
      await line.hover();
      await line.locator('[data-inbox-mark]').first().click();
      await expect(quiet(owner)).toHaveCount(0, { timeout: 12_000 });
      await expect.poll(async () => (await says(owner)).text, { timeout: 12_000 }).toBe('1');
      seen['i unread label'] = (await says(owner)).label;
      await saveShot(owner, out, 'i-unread.png');
      await chat(manager, room, said); // read again
      await expect(quiet(owner)).toHaveText('2', { timeout: 15_000 });
      expect(await owner.evaluate(() => (window as unknown as { sameDocument?: boolean }).sameDocument)).toBe(true);
    });
    await step('k: an emoji on a to-do is a reply as long as it stands, on the whole message and on words of it', async () => {
      const word = (id: string) => mark(owner, id);
      const tick = async () => {
        await row(owner, seed.main_msg_id).locator('[data-message-bubble]').first().click();
        const button = owner.locator('[data-message-bar] button').filter({ hasText: '✅' }).first();
        await expect(button).toBeVisible({ timeout: 8_000 });
        await reacted(owner, () => button.click());
      };
      await chat(owner, seed.main_chat_id, seed.main_msg_id);
      await expect(quiet(owner)).toHaveText('2', { timeout: 15_000 });
      await tick();
      await expect(quiet(owner)).toHaveText('1', { timeout: 10_000 });
      await expect(word(seed.main_msg_id)).toContainText('你回过了', { timeout: 10_000 });
      await owner.keyboard.press('Escape');
      await saveShot(owner, out, 'k-ticked.png');
      await list(owner);
      await expect(owner.locator('[data-todo-tab] [data-todo-answered]:not([data-flip-ghost] *)')).toHaveCount(1, { timeout: 10_000 });
      seen['k pale'] = await owner.locator('[data-todo-answered-word]').allInnerTexts();
      await saveShot(owner, out, 'k-list.png');
      await chat(owner, seed.main_chat_id, seed.main_msg_id);
      await tick(); // the same one again takes it back
      await expect(quiet(owner)).toHaveText('2', { timeout: 10_000 });
      await expect(word(seed.main_msg_id)).not.toContainText('回过了');

      // Another person, on words of the other one; the owner only looks on.
      await chat(manager, room, said);
      const onWords = async () => {
        await choose(manager, said, WORDS);
        const button = manager.locator('[role="toolbar"]:has([data-selection-items]) button[aria-label="✅"]').first();
        await expect(button).toBeVisible({ timeout: 8_000 });
        await saveShot(manager, out, 'k-words.png');
        await reacted(manager, () => button.click());
      };
      await onWords();
      await expect(quiet(owner)).toHaveText('1', { timeout: 12_000 });
      await list(owner);
      await expect(owner.locator('[data-todo-tab] [data-todo-answered]:not([data-flip-ghost] *)')).toHaveCount(1, { timeout: 10_000 });
      seen['k pale by another'] = await owner.locator('[data-todo-answered-word]').allInnerTexts();
      await saveShot(owner, out, 'k-by-another.png');
      expect(seen['k pale by another']).toHaveLength(1);
      expect((seen['k pale by another'] as string[])[0]).not.toBe('你回过了');
      await chat(manager, room, said);
      await manager.locator('[data-word-mark]').first().click({ timeout: 20_000 }); // The small one on the words opens its own.
      const his = manager.locator('button:visible:not([data-word-mark])').filter({ hasText: '✅' }).first();
      await expect(his).toBeVisible({ timeout: 8_000 });
      await reacted(manager, () => his.click());
      await expect(quiet(owner)).toHaveText('2', { timeout: 12_000 });
    });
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
      await expect(viewer.locator('[data-inbox-todo-count]')).toHaveCount(0);
      expect(await viewer.locator('a[href="/inbox"][aria-label]').first().getAttribute('aria-label')).not.toContain('待办');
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
    await step('j: the last one struck leaves nothing on the icon', async () => {
      await list(owner);
      await strikeInList(owner, WHOLE);
      await expect(quiet(owner)).toHaveText('1', { timeout: 8_000 });
      await rows(owner).first().hover();
      await kept(owner, () => rows(owner).first().locator('[data-todo-cross]').first().click());
      await expect(quiet(owner)).toHaveCount(0, { timeout: 8_000 });
      expect(await says(owner)).toEqual({ label: '收件箱', text: '', quiet: 0 });
      await saveShot(owner, out, 'j-none.png');
    });
    await step('l: 待办 under a message opens the list with this row in sight, on the computer and the phone', async () => {
      for (let k = 0; k < 26; k += 1) expect(await putTodo(owner, room, said, { words: { text: WHOLE.slice(k % 20, (k % 20) + 4 + Math.floor(k / 20)), nth: 0 }, waits: true })).toBe(200);
      await chat(owner, seed.main_chat_id, seed.main_msg_id);
      await bar(owner, seed.main_msg_id, '待办');
      const phoneContext = await browser.newContext({ ignoreHTTPSErrors: true, viewport: { width: 390, height: 844 }, hasTouch: true, locale: 'zh-CN', storageState: await ownerContext.storageState() });
      await stubVoiceWorklet(phoneContext);
      const phone = await phoneContext.newPage();
      for (const [name, page] of [['desk', owner], ['phone', phone]] as const) {
        await chat(page, seed.main_chat_id, seed.main_msg_id);
        const press = row(page, seed.main_msg_id).locator('button[data-todo-mark]');
        await expect(press).toBeVisible({ timeout: 12_000 });
        if (name === 'phone') await press.tap(); else await press.click();
        await page.waitForURL((url) => url.pathname === '/inbox', { timeout: 10_000 });
        await expect(page.locator('[data-message-bar]')).toHaveCount(0);
        await expect(page.locator('[data-inbox-filter="todo"]')).toHaveAttribute('aria-selected', 'true', { timeout: 10_000 });
        await page.waitForTimeout(900);
        seen[`l ${name} rows`] = await rows(page).count();
        const box = await page.locator(`[data-todo="${seed.main_msg_id}:1"]:not([data-flip-ghost] *)`).boundingBox();
        seen[`l ${name} box`] = box;
        await saveShot(page, out, `l-${name}.png`);
        expect(box!.y).toBeGreaterThan(60);
        expect(box!.y + box!.height).toBeLessThan(name === 'phone' ? 760 : 800);
        await page.goBack();
        await page.waitForURL((url) => url.pathname === `/chat/${seed.main_chat_id}`, { timeout: 10_000 });
        await page.goForward();
        await expect(page.locator('[data-inbox-filter="todo"]')).toHaveAttribute('aria-selected', 'true', { timeout: 10_000 });
        await page.reload({ waitUntil: 'domcontentloaded' }).catch(async () => { await page.waitForTimeout(800); await gotoWithRetry(page, `${origin}/inbox`); });
        await expect(page.locator('[data-inbox-filter="unread"]')).toHaveAttribute('aria-selected', 'true', { timeout: 15_000 });
      }
      await phoneContext.close();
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
