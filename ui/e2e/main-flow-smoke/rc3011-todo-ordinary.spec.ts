import fs from 'node:fs/promises';
import path from 'node:path';

import { expect, test, type Page } from '@playwright/test';

import { installBrowserLoopbackGuard, type EgressViolation } from './harnessClient';
import { attachIssueTracker, gotoWithRetry, signInPage, type PageIssueLog } from './rc34Row7Client';
import { Rc36Row9ManagedHarness } from './rc36Row9Client';

type Rc3011TodoSeed = {
  project_id: string;
  ordinary_chat_id: string;
  ordinary_chat_title: string;
  ordinary_msg_id: string;
  main_chat_id: string;
  main_msg_id: string;
  runtime_info: { vibe_file: string; version: string };
};

const DESKTOP = { width: 1280, height: 800 };

async function saveShot(page: Page, dir: string, name: string): Promise<string> {
  await page.waitForTimeout(350);
  await fs.mkdir(dir, { recursive: true });
  const fp = path.join(dir, `${name}.png`);
  await page.screenshot({ path: fp, fullPage: false, animations: 'disabled', timeout: 25_000 }).catch(async () => {
    await page.screenshot({ path: fp, fullPage: false, timeout: 25_000 }).catch(() => {});
  });
  const text = await page.evaluate(() => (document.body?.innerText || '').trim());
  await fs.writeFile(path.join(dir, `${name}.txt`), `URL: ${page.url()}\n\n${text}\n`, 'utf-8');
  return `${name}.png`;
}

async function setIdpRole(controlUrl: string, role: 'owner' | 'member' | 'viewer'): Promise<void> {
  const res = await fetch(`${controlUrl}/__control/idp-role`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ role, sub: `rc3011-${role}-sub`, email: `rc3011-${role}@example.test` }),
  });
  expect(res.ok, `setIdpRole(${role}) failed`).toBe(true);
}

async function spaGo(page: Page, baseUrl: string, targetPath: string): Promise<void> {
  if (page.url().startsWith(baseUrl)) {
    await page.evaluate((p) => {
      window.history.pushState({}, '', p);
      window.dispatchEvent(new PopStateEvent('popstate'));
    }, targetPath);
    await page.waitForTimeout(550);
  } else {
    await gotoWithRetry(page, `${baseUrl}${targetPath}`);
  }
}

test('RC11 #7260 Ordinary-Chat 待办 (a–f): owner, manager (管理者), and viewer in Chromium & WebKit', async ({ browser }, testInfo) => {
  test.setTimeout(360_000);
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/ftm-reports', `Todo7260-${engine}`);
  await fs.mkdir(outDir, { recursive: true });

  const harness = new Rc36Row9ManagedHarness();
  const observations: Record<string, unknown> = { engine };
  const faults: string[] = [];

  try {
    const ready = await harness.start('rc3011_todo');
    const baseUrl = ready.instances.a.origin;
    const controlUrl = ready.control_url;
    const seed = ready.seed_meta as unknown as Rc3011TodoSeed;
    const allowedHosts = new Set([new URL(baseUrl).host, '127.0.0.1', 'localhost', new URL(ready.idp_issuer).host]);
    observations['seed'] = seed;
    expect(seed.runtime_info.version).toBe(process.env.TARGET_VERSION || '3.3.0rc11');

    // =========================================================================
    // 1. OWNER: (a) ordinary chat 待办, (b) reload + jump, (c) selection 待办,
    //           (d) strike in bar + strike in list + 放回来, (e) partner main chat
    // =========================================================================
    await setIdpRole(controlUrl, 'owner');
    const ownerCtx = await browser.newContext({ viewport: DESKTOP, locale: 'zh-CN', ignoreHTTPSErrors: true });
    await ownerCtx.addInitScript(() => {
      try { window.localStorage.setItem('i18nextLng', 'zh'); } catch { /* ignore */ }
    });
    const egress: EgressViolation[] = await installBrowserLoopbackGuard(ownerCtx, allowedHosts);
    const issues: PageIssueLog = { consoleErrors: [], pageErrors: [], failedRequests: [], http5xx: [], http4xx: [] };
    const loginPg = await ownerCtx.newPage();
    await signInPage(loginPg, baseUrl);
    await loginPg.close();
    const page = await ownerCtx.newPage();
    attachIssueTracker(page, issues);

    // (a) Ordinary chat (no partner): tap agent answer -> bar has 待办 -> click -> mark under bubble + Inbox 待办 row shows CHAT TITLE & program sign!
    await gotoWithRetry(page, `${baseUrl}/chat/${seed.ordinary_chat_id}`);
    const ordBubble = page.locator('main [data-message-bubble]').filter({ hasText: '普通对话待办的回答' }).first();
    await expect(ordBubble, '1a: ordinary chat agent answer must be visible').toBeVisible({ timeout: 20_000 });
    await ordBubble.click();
    const bar = page.locator('[data-message-bar][role="toolbar"]').first();
    await expect(bar, '1a: message bar must open on ordinary chat answer').toBeVisible({ timeout: 10_000 });
    const addTodoBtn = bar.getByRole('button', { name: /^待办$/ }).first();
    await expect(addTodoBtn, '1a: message bar in ordinary chat must offer 「待办」').toBeVisible({ timeout: 8_000 });
    await saveShot(page, outDir, '1a-ordinary-bar');
    await addTodoBtn.click();
    // Mark stands under bubble — assert exact [data-todo-mark] attribute (never match text inside bubble body!)
    const bubbleRow = page.locator('main [data-message-id]').filter({ hasText: '普通对话待办的回答' }).first();
    await expect(bubbleRow.locator('[data-todo-mark]'), '1a: [data-todo-mark] must appear under ordinary chat bubble').toHaveCount(1, { timeout: 10_000 });
    await saveShot(page, outDir, '1a-ordinary-marked');

    // Open /inbox -> 待办 tab -> row shows CHAT TITLE (普通待办测试对话) and program sign (SVG, NOT partner avatar img)!
    await spaGo(page, baseUrl, '/inbox');
    await page.getByRole('tab', { name: /待办/ }).or(page.getByRole('button', { name: /^待办/ })).first().click();
    const todoRow = page.locator('main, #app-shell-scroll').locator('button, a, li, div').filter({ hasText: seed.ordinary_chat_title }).filter({ hasText: '普通对话待办的回答' }).first();
    await expect(todoRow, '1a: Inbox 待办 list must show row with ordinary chat title').toBeVisible({ timeout: 15_000 });
    const rowAvatarImgCount = await todoRow.locator('img').count();
    const rowProgramSvgCount = await todoRow.locator('svg').count();
    expect(rowAvatarImgCount, '1a: ordinary chat 待办 row must wear program sign, NOT partner face img').toBe(0);
    expect(rowProgramSvgCount, '1a: ordinary chat 待办 row must render program SVG icon').toBeGreaterThanOrEqual(1);
    await saveShot(page, outDir, '1a-inbox-todo-row');
    observations['1a'] = { markedUnderBubble: true, chatTitleInInbox: true, rowAvatarImgCount, rowProgramSvgCount };

    // (b) Reload -> still there -> click row -> leads to that chat and that message!
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.getByRole('tab', { name: /待办/ }).or(page.getByRole('button', { name: /^待办/ })).first().click();
    const todoRowReload = page.locator('main, #app-shell-scroll').getByText(seed.ordinary_chat_title, { exact: false }).first();
    await expect(todoRowReload, '1b: 待办 row must survive reload').toBeVisible({ timeout: 15_000 });
    await todoRowReload.click();
    await expect.poll(() => new URL(page.url()).pathname, { timeout: 15_000, message: '1b: clicking row must jump to ordinary chat' }).toBe(`/chat/${seed.ordinary_chat_id}`);
    await expect(page.locator('main [data-message-id]').filter({ hasText: '普通对话待办的回答' }).locator('[data-todo-mark]'), '1b: [data-todo-mark] under bubble must survive reload').toHaveCount(1, { timeout: 15_000 });
    await saveShot(page, outDir, '1b-reload-and-jump');
    observations['1b'] = { survivedReloadAndJumped: true };

    // (c) Select a few words (`关键选区片段`) inside the same answer -> click 待办 -> 2nd row with those words!
    const selectedOk = await page.evaluate(() => {
      const bubbles = Array.from(document.querySelectorAll('main [data-message-bubble]'));
      const target = bubbles.find((b) => (b.textContent || '').includes('关键选区片段'));
      if (!target) return false;
      const walker = document.createTreeWalker(target, NodeFilter.SHOW_TEXT);
      let node: Node | null;
      while ((node = walker.nextNode())) {
        const idx = (node.textContent || '').indexOf('关键选区片段');
        if (idx >= 0) {
          const range = document.createRange();
          range.setStart(node, idx);
          range.setEnd(node, idx + '关键选区片段'.length);
          const sel = window.getSelection();
          sel?.removeAllRanges();
          sel?.addRange(range);
          document.dispatchEvent(new Event('selectionchange'));
          target.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }));
          return true;
        }
      }
      return false;
    });
    expect(selectedOk, '1c: selection range on 关键选区片段 must succeed').toBe(true);
    const selTodoBtn = page.locator('[role="toolbar"] button, button').filter({ hasText: /^待办$/ }).last();
    await expect(selTodoBtn, '1c: selection toolbar must offer 「待办」').toBeVisible({ timeout: 10_000 });
    await saveShot(page, outDir, '1c-selection-toolbar');
    await selTodoBtn.click();
    await page.waitForTimeout(400);

    await spaGo(page, baseUrl, '/inbox');
    await page.getByRole('tab', { name: /待办/ }).or(page.getByRole('button', { name: /^待办/ })).first().click();
    await expect(page.locator('main, #app-shell-scroll').getByText('关键选区片段', { exact: false }).first(), '1c: Inbox 待办 must show 2nd row with selected words 关键选区片段').toBeVisible({ timeout: 15_000 });
    await saveShot(page, outDir, '1c-inbox-two-rows');
    observations['1c'] = { selectionTodoSecondRowVisible: true };

    // (d) Strike whole-message to-do in the bar (in chat) AND assert [data-todo-mark] is GONE once both are struck;
    //     strike the selection row in the list -> moves to 今天划掉的 -> put one back (放回来) & assert which item returned!
    await spaGo(page, baseUrl, `/chat/${seed.ordinary_chat_id}`);
    const ordRowD = page.locator('main [data-message-id]').filter({ hasText: '普通对话待办的回答' }).first();
    const ordBubbleD = ordRowD.locator('[data-message-bubble]').first();
    await ordBubbleD.click();
    const barD = page.locator('[data-message-bar][role="toolbar"]').first();
    await expect(barD).toBeVisible({ timeout: 10_000 });
    await barD.getByRole('button', { name: /^划掉$/ }).first().click();
    await page.waitForTimeout(400);
    // Note: bubble still has the selection to-do (关键选区片段) waiting until we strike it in the list too!
    await saveShot(page, outDir, '1d-struck-in-bar');

    await spaGo(page, baseUrl, '/inbox');
    await page.getByRole('tab', { name: /待办/ }).or(page.getByRole('button', { name: /^待办/ })).first().click();
    // Strike the remaining waiting row (关键选区片段) right in the list!
    const listStrikeBtn = page.locator('main, #app-shell-scroll').getByRole('button', { name: /划掉/ }).first();
    await expect(listStrikeBtn, '1d: waiting row in Inbox 待办 must offer 划掉 button').toBeVisible({ timeout: 12_000 });
    await listStrikeBtn.click();
    await expect(page.locator('main, #app-shell-scroll').getByText(/今天划掉的/).first(), '1d: struck rows must appear under 今天划掉的').toBeVisible({ timeout: 12_000 });
    await saveShot(page, outDir, '1d-struck-in-list');

    // Verify in chat that [data-todo-mark] is now GONE from the ordinary bubble!
    await spaGo(page, baseUrl, `/chat/${seed.ordinary_chat_id}`);
    await expect(page.locator('main [data-message-id]').filter({ hasText: '普通对话待办的回答' }).locator('[data-todo-mark]'), '1d: after striking in bar & list, [data-todo-mark] must be GONE from bubble').toHaveCount(0, { timeout: 10_000 });
    await saveShot(page, outDir, '1d-mark-gone-in-chat');

    // Put one back (`放回来`) and assert the restored waiting row names the ordinary chat!
    await spaGo(page, baseUrl, '/inbox');
    await page.getByRole('tab', { name: /待办/ }).or(page.getByRole('button', { name: /^待办/ })).first().click();
    const putBackBtn = page.locator('main, #app-shell-scroll').getByRole('button', { name: /放回来/ }).first();
    await expect(putBackBtn, '1d: struck section must offer 「放回来」 button').toBeVisible({ timeout: 10_000 });
    await putBackBtn.click();
    await expect(page.locator('main, #app-shell-scroll').getByRole('button', { name: /划掉/ }).first(), '1d: putting one back must restore an active waiting row').toBeVisible({ timeout: 12_000 });
    const restoredWaitingText = await page.locator('main, #app-shell-scroll').first().innerText();
    expect(restoredWaitingText, '1d: restored waiting row must name the ordinary chat title').toContain(seed.ordinary_chat_title);
    await saveShot(page, outDir, '1d-put-back');
    observations['1d'] = { struckInBarAndList: true, markGoneInChatVerified: true, putBackRestoredChatTitle: seed.ordinary_chat_title };

    // (e) Partner's main chat (`ses_main`): verify old road still works ([data-todo-mark] appears, strike clears it, put back works)!
    await spaGo(page, baseUrl, `/chat/${seed.main_chat_id}`);
    const mainRow = page.locator('main [data-message-id]').filter({ hasText: '主伙伴旧路测试回答' }).first();
    const mainBubble = mainRow.locator('[data-message-bubble]').first();
    await expect(mainBubble).toBeVisible({ timeout: 15_000 });
    await mainBubble.click();
    const mainBar = page.locator('[data-message-bar][role="toolbar"]').first();
    await mainBar.getByRole('button', { name: /^待办$/ }).first().click();
    await expect(mainRow.locator('[data-todo-mark]'), '1e: [data-todo-mark] must appear on partner main chat bubble').toHaveCount(1, { timeout: 10_000 });
    await saveShot(page, outDir, '1e-partner-main-marked');
    observations['1e'] = { partnerMainTodoWorked: true };

    await ownerCtx.close();

    // =========================================================================
    // 2. (f) MANAGER (管理者, role="member"): (a) add 待办 -> [data-todo-mark] visible;
    //        (d) strike in bar -> [data-todo-mark] GONE; put back in list -> [data-todo-mark] BACK & WAITING!
    // =========================================================================
    await setIdpRole(controlUrl, 'member');
    const mgrCtx = await browser.newContext({ viewport: DESKTOP, locale: 'zh-CN', ignoreHTTPSErrors: true });
    await mgrCtx.addInitScript(() => {
      try { window.localStorage.setItem('i18nextLng', 'zh'); } catch { /* ignore */ }
    });
    egress.push(...(await installBrowserLoopbackGuard(mgrCtx, allowedHosts)));
    const mgrLogin = await mgrCtx.newPage();
    await signInPage(mgrLogin, baseUrl);
    await mgrLogin.close();
    const mgrPage = await mgrCtx.newPage();
    attachIssueTracker(mgrPage, issues);

    await gotoWithRetry(mgrPage, `${baseUrl}/chat/${seed.ordinary_chat_id}`);
    const mgrOrdRow = mgrPage.locator('main [data-message-id]').filter({ hasText: '普通对话待办的回答' }).first();
    const mgrOrdBubble = mgrOrdRow.locator('[data-message-bubble]').first();
    await expect(mgrOrdBubble).toBeVisible({ timeout: 20_000 });
    // Ensure a whole-message to-do is added by Manager (if Owner left only selection to-do, bar offers 待办; if whole-msg waiting, strike then add!)
    await mgrOrdBubble.click();
    const mgrBar = mgrPage.locator('[data-message-bar][role="toolbar"]').first();
    await expect(mgrBar).toBeVisible({ timeout: 10_000 });
    const mgrHasAdd = (await mgrBar.getByRole('button', { name: /^待办$/ }).count()) > 0;
    if (mgrHasAdd) {
      await mgrBar.getByRole('button', { name: /^待办$/ }).first().click();
      await expect(mgrOrdRow.locator('[data-todo-mark]'), '1f Manager (a): [data-todo-mark] must be visible after adding').toHaveCount(1, { timeout: 10_000 });
    }
    // Manager (d): strike via bar -> confirm mark clears or whole-msg struck; strike any remaining in list -> assert mark GONE -> put back -> assert [data-todo-mark] BACK & WAITING!
    await mgrOrdBubble.click();
    const mgrBar2 = mgrPage.locator('[data-message-bar][role="toolbar"]').first();
    await expect(mgrBar2.getByRole('button', { name: /^划掉$/ }).first(), '1f Manager (d): bar must offer 划掉').toBeVisible({ timeout: 10_000 });
    await mgrBar2.getByRole('button', { name: /^划掉$/ }).first().click();
    await mgrPage.waitForTimeout(400);
    await spaGo(mgrPage, baseUrl, '/inbox');
    const mgrTodoTab = mgrPage.getByRole('tab', { name: /待办/ }).or(mgrPage.getByRole('button', { name: /^待办/ })).first();
    await expect(mgrTodoTab, '1f Manager: Inbox must offer 待办 tab').toBeVisible({ timeout: 12_000 });
    await mgrTodoTab.click();
    // Strike any remaining waiting row of ordinary chat so mark is provably 0, then put one back!
    const mgrWaitingStrike = mgrPage.locator('main, #app-shell-scroll').locator('button, a, li, div').filter({ hasText: seed.ordinary_chat_title }).getByRole('button', { name: /划掉/ }).first();
    if ((await mgrWaitingStrike.count()) > 0 && (await mgrWaitingStrike.isVisible())) {
      await mgrWaitingStrike.click();
      await mgrPage.waitForTimeout(350);
    }
    await spaGo(mgrPage, baseUrl, `/chat/${seed.ordinary_chat_id}`);
    await expect(mgrPage.locator('main [data-message-id]').filter({ hasText: '普通对话待办的回答' }).locator('[data-todo-mark]'), '1f Manager (d): [data-todo-mark] must be GONE after Manager strikes').toHaveCount(0, { timeout: 10_000 });
    await saveShot(mgrPage, outDir, '1f-manager-struck-mark-gone');

    // Manager puts one back (`放回来`) AND verifies [data-todo-mark] is ACTIVELY WAITING on Manager's page right before Viewer signs in!
    await spaGo(mgrPage, baseUrl, '/inbox');
    await mgrPage.getByRole('tab', { name: /待办/ }).or(mgrPage.getByRole('button', { name: /^待办/ })).first().click();
    const mgrPutBack = mgrPage.locator('main, #app-shell-scroll').getByRole('button', { name: /放回来/ }).first();
    await expect(mgrPutBack, '1f Manager (d): struck section must offer 放回来').toBeVisible({ timeout: 10_000 });
    await mgrPutBack.click();
    await expect(mgrPage.locator('main, #app-shell-scroll').getByRole('button', { name: /划掉/ }).first(), '1f Manager (d): 放回来 must restore active waiting row').toBeVisible({ timeout: 12_000 });
    await saveShot(mgrPage, outDir, '1f-manager-put-back-inbox');

    await spaGo(mgrPage, baseUrl, `/chat/${seed.ordinary_chat_id}`);
    await expect(mgrPage.locator('main [data-message-id]').filter({ hasText: '普通对话待办的回答' }).locator('[data-todo-mark]'), '1f positive control: [data-todo-mark] MUST be actively waiting on Manager page right before Viewer check').toHaveCount(1, { timeout: 12_000 });
    await saveShot(mgrPage, outDir, '1f-manager-waiting-positive-control');
    await mgrCtx.close();
    observations['1f_manager'] = { addedAndMarked: true, struckAndMarkGone: true, putBackAndWaitingBeforeViewer: true };

    // =========================================================================
    // 3. (f) VIEWER (non-manager, role="viewer"): while to-do is ACTIVELY WAITING on that exact message,
    //        assert ZERO [data-todo-mark] under bubble, NO 待办/划掉 in bar, NO 待办 tab in Inbox, ZERO 403s!
    // =========================================================================
    await setIdpRole(controlUrl, 'viewer');
    const viewerCtx = await browser.newContext({ viewport: DESKTOP, locale: 'zh-CN', ignoreHTTPSErrors: true });
    await viewerCtx.addInitScript(() => {
      try { window.localStorage.setItem('i18nextLng', 'zh'); } catch { /* ignore */ }
    });
    egress.push(...(await installBrowserLoopbackGuard(viewerCtx, allowedHosts)));
    const viewerIssues: PageIssueLog = { consoleErrors: [], pageErrors: [], failedRequests: [], http5xx: [], http4xx: [] };
    const vLogin = await viewerCtx.newPage();
    await signInPage(vLogin, baseUrl);
    await vLogin.close();
    const vPage = await viewerCtx.newPage();
    attachIssueTracker(vPage, viewerIssues);

    await gotoWithRetry(vPage, `${baseUrl}/chat/${seed.ordinary_chat_id}`);
    const vOrdRow = vPage.locator('main [data-message-id]').filter({ hasText: '普通对话待办的回答' }).first();
    const vOrdBubble = vOrdRow.locator('[data-message-bubble]').first();
    await expect(vOrdBubble).toBeVisible({ timeout: 20_000 });
    const vRowMarks = await vOrdRow.locator('[data-todo-mark]').count();
    expect(vRowMarks, '1f Viewer: ZERO [data-todo-mark] under bubble even while to-do actively waits').toBe(0);
    await vOrdBubble.click();
    const vBar = vPage.locator('[data-message-bar][role="toolbar"]').first();
    await expect(vBar, '1f Viewer: message bar must still open (Copy/收藏)').toBeVisible({ timeout: 10_000 });
    expect(await vBar.getByRole('button', { name: /^(待办|划掉)$/ }).count(), '1f Viewer: NO 待办/划掉 in bar').toBe(0);
    await saveShot(vPage, outDir, '1f-viewer-ordinary-bar');

    await spaGo(vPage, baseUrl, '/inbox');
    await expect(vPage.locator('main, #app-shell-scroll').getByText(/收件箱/).first()).toBeVisible({ timeout: 15_000 });
    expect(await vPage.getByRole('tab', { name: /待办/ }).or(vPage.getByRole('button', { name: /^待办/ })).count(), '1f Viewer: NO 待办 tab in Inbox').toBe(0);
    const viewerTodo403s = viewerIssues.http4xx.filter((e) => e.status === 403 && /\/api\/todos/.test(e.url));
    expect(viewerTodo403s, '1f Viewer: ZERO /api/todos 403s').toEqual([]);
    expect(viewerIssues.http5xx, '1f Viewer: ZERO 5xx').toEqual([]);
    expect(viewerIssues.pageErrors, '1f Viewer: ZERO pageErrors').toEqual([]);
    await saveShot(vPage, outDir, '1f-viewer-inbox-no-todo');
    await viewerCtx.close();

    observations['1f_viewer'] = {
      rowMarks: vRowMarks,
      barTodoCount: 0,
      inboxTodoTabCount: 0,
      todo403Count: viewerTodo403s.length,
      roleNote: 'Personal-instance RBAC has owner, member (管理者, can_manage_instance=true), and viewer (can_manage_instance=false).',
    };

    expect(egress, `Zero external egress allowed: ${JSON.stringify(egress)}`).toEqual([]);
    expect(issues.http5xx, `Zero 5xx allowed: ${JSON.stringify(issues.http5xx)}`).toEqual([]);
    expect(issues.pageErrors, `Zero pageErrors allowed: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
  } catch (err) {
    faults.push(err instanceof Error ? err.message : String(err));
    throw err;
  } finally {
    await fs.writeFile(path.join(outDir, 'report-rc3011-todo.json'), JSON.stringify({ engine, faults, observations }, null, 2), 'utf-8');
    await harness.stop();
  }
});
