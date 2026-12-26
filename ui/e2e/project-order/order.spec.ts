import { expect, test, type Page } from '@playwright/test';

const tree = (page: Page) => page.getByTestId('desktop-tree').or(page.getByTestId('mobile-tree')).filter({ visible: true });
const rows = (page: Page) => tree(page).locator('[data-project-id]');
const header = (page: Page, index: number) => rows(page).nth(index).locator('.project-drag-header');
const ids = (page: Page) => rows(page).evaluateAll((elements) => elements.map((el) => el.getAttribute('data-project-id')));
// A preview or a transform left over from cancellation does not establish the
// current collision target. The product announces it after updating drag state.
// It stands at the end of the page, one for each list; only the list being ordered speaks.
const announcement = (page: Page) => page.locator('body > [role="status"]').filter({ hasText: /\S/ });
const expectDragPosition = (page: Page, position: number) =>
  expect(announcement(page)).toHaveText(`Avibe, position ${position} of 8.`);

test.beforeEach(async ({ page }) => {
  await page.goto('/e2e/project-order/fixture.html');
  await expect(rows(page)).toHaveCount(8);
});

test('only the folder icon advertises dragging; the title remains a click target', async ({ page, isMobile }, testInfo) => {
  const first = header(page, 0);
  const title = first.getByText('Avibe', { exact: true });
  // The folder is the row's one icon: there is no disclosure chevron, the folder
  // opens with the project (ui/design: mobile/workbench-tab/team).
  const icons = first.locator('.project-drag-icon');
  for (const expanded of [false, true]) {
    if (expanded) await title.click();
    await expect(first).toHaveCSS('cursor', 'pointer');
    await title.hover();
    await expect(title).toHaveCSS('cursor', 'pointer');
    await expect(icons).toHaveCount(1);
    await expect(first).toHaveAttribute('aria-expanded', String(expanded));
    for (const icon of await icons.all()) {
      await icon.hover();
      await expect(icon).toHaveCSS('cursor', 'grab');
    }
    for (const label of await first.locator('span').all()) {
      await expect(label).toHaveCSS('cursor', 'pointer');
    }
  }
  await expect(rows(page).first().getByText('Conversation 1', { exact: true })).toBeVisible();
  await icons.first().click();
  await expect(rows(page).first().getByText('Conversation 1', { exact: true })).not.toBeVisible();
  await icons.first().click();
  await expect(rows(page).first().getByText('Conversation 1', { exact: true })).toBeVisible();
  await title.hover();
  await page.screenshot({ path: testInfo.outputPath('project-cursor-targets.png'), scale: 'css' });
  if (!isMobile) {
    await first.focus();
    await page.keyboard.press('Space', { delay: 80 });
    await expect(first).toHaveCSS('cursor', 'grabbing');
    await expect(title).toHaveCSS('cursor', 'grabbing');
    for (const icon of await icons.all()) await expect(icon).toHaveCSS('cursor', 'grabbing');
    await page.keyboard.press('Escape');
    await expect(title).toHaveCSS('cursor', 'pointer');
  }
});

test('a project that cannot be reordered keeps click cursors on its icons', async ({ page }) => {
  await page.evaluate(() => localStorage.setItem('project-order-fixture', JSON.stringify(['project-0'])));
  await page.reload();
  await expect(rows(page)).toHaveCount(1);
  const first = header(page, 0);
  await expect(first).not.toHaveAttribute('aria-describedby');
  await expect(first).toHaveCSS('cursor', 'pointer');
  for (const icon of await first.locator('.project-drag-icon').all()) {
    await expect(icon).toHaveCSS('cursor', 'pointer');
  }
  await first.getByText('Avibe', { exact: true }).click();
  await expect(rows(page).first().getByText('Conversation 1', { exact: true })).toBeVisible();
});

test('header click expands; a direct drag animates neighbors and persists across reload', async ({ page, isMobile }, testInfo) => {
  await header(page, 0).click();
  await expect(rows(page).first().getByText('Conversation 1', { exact: true })).toBeVisible();
  await header(page, 0).click();
  const first = (await header(page, 0).boundingBox())!;
  const third = (await header(page, 2).boundingBox())!;
  const x = first.x + first.width / 2;
  const startY = first.y + first.height / 2;
  const endY = third.y + third.height / 2;
  const cdp = isMobile ? await page.context().newCDPSession(page) : null;
  if (cdp) {
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y: startY }] });
    await expect(page.locator('[data-project-drag-preview]')).toBeVisible();
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x, y: endY }] });
  } else {
    await page.mouse.move(x, startY);
    await page.mouse.down();
    await page.mouse.move(x, endY, { steps: 12 });
  }
  await expect(page.locator('[data-project-drag-preview]')).toBeVisible();
  // Over the third row, the second moves up into the first row's place, and slides there. (A pickup
  // gives every row a zero translate, which is not a move yet.)
  await expect.poll(() => rows(page).nth(1).evaluate((el) => getComputedStyle(el).transform)).toMatch(/-\d/);
  expect(await rows(page).nth(1).evaluate((el) => getComputedStyle(el).transitionDuration)).toBe('0.22s');
  await page.screenshot({ path: testInfo.outputPath('project-drag.png'), scale: 'css' });
  if (cdp) await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  else await page.mouse.up();
  await expect.poll(() => ids(page)).toEqual(['project-1', 'project-2', 'project-0', 'project-3', 'project-4', 'project-5', 'project-6', 'project-7']);
  await expect(page.locator('[data-project-drag-preview]')).toHaveCount(0);
  await expect(rows(page).nth(2).getByText('Conversation 1', { exact: true })).not.toBeVisible();
  await page.reload();
  await expect.poll(() => ids(page)).toEqual(['project-1', 'project-2', 'project-0', 'project-3', 'project-4', 'project-5', 'project-6', 'project-7']);
  await page.screenshot({ path: testInfo.outputPath('project-order.png'), scale: 'css' });
});

test('keyboard movement and cancellation use the existing header', async ({ page }) => {
  const original = await ids(page);
  await header(page, 0).focus();
  // The sensor installs document listeners on the next task after pickup.
  await page.keyboard.press('Space', { delay: 80 });
  await expect(page.locator('[data-project-drag-preview]')).toBeVisible();
  await expectDragPosition(page, 1);
  await page.keyboard.press('ArrowDown');
  await expectDragPosition(page, 2);
  await page.keyboard.press('Escape');
  await expect(announcement(page)).toHaveText('Project move cancelled.');
  await expect(page.locator('[data-project-drag-preview]')).toHaveCount(0);
  expect(await ids(page)).toEqual(original);
  await header(page, 0).focus();
  await page.keyboard.press('Space', { delay: 80 });
  await expect(page.locator('[data-project-drag-preview]')).toBeVisible();
  await expectDragPosition(page, 1);
  await page.keyboard.press('ArrowDown');
  await expectDragPosition(page, 2);
  await expect.poll(() => rows(page).nth(1).evaluate((el) => getComputedStyle(el).transform)).toMatch(/-\d/);
  await page.keyboard.press('Space');
  await expect.poll(() => ids(page)).toEqual([original[1], original[0], ...original.slice(2)]);
});

test('an expanded project carries its sessions through a drag', async ({ page, isMobile }) => {
  if (!isMobile) {
    // Keep this desktop case about reordering an expanded project, rather than
    // testing the sidebar's auto-scroll behavior while the pointer is outside
    // the viewport. Preserve the device width so the responsive layout stays
    // the same as the normal Desktop Chrome project.
    const viewport = page.viewportSize();
    await page.setViewportSize({ width: viewport?.width ?? 1280, height: 1000 });
  }
  await header(page, 0).click();
  await expect(rows(page).first().getByText('Conversation 1', { exact: true })).toBeVisible();
  const source = (await header(page, 0).boundingBox())!;
  const target = (await header(page, 1).boundingBox())!;
  const treeBox = (await tree(page).boundingBox())!;
  expect(target.y).toBeGreaterThanOrEqual(treeBox.y);
  expect(target.y + target.height).toBeLessThanOrEqual(treeBox.y + treeBox.height);
  expect(target.y + target.height).toBeLessThanOrEqual(page.viewportSize()!.height);
  const x = source.x + source.width / 2;
  const y = source.y + source.height / 2;
  const dest = target.y + target.height / 2;
  if (isMobile) {
    const cdp = await page.context().newCDPSession(page);
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] });
    await expect(page.locator('[data-project-drag-preview]')).toBeVisible();
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x, y: dest }] });
    await expect.poll(() => rows(page).nth(1).evaluate((el) => getComputedStyle(el).transform)).not.toBe('none');
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  } else {
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x, dest, { steps: 15 });
    await page.mouse.up();
  }
  await expect.poll(async () => (await ids(page)).indexOf('project-0')).toBe(1);
  await expect(tree(page).locator('[data-project-id="project-0"]').getByText('Conversation 1', { exact: true })).toBeVisible();
});

test('a normal touch swipe scrolls without changing order', async ({ page, isMobile }) => {
  test.skip(!isMobile);
  await header(page, 0).click();
  await expect(rows(page).first().getByText('Conversation 1', { exact: true })).toBeVisible();
  const original = await ids(page);
  const box = (await header(page, 1).boundingBox())!;
  const x = box.x + box.width / 2;
  const y = box.y + box.height / 2;
  const cdp = await page.context().newCDPSession(page);
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] });
  for (let offset = 20; offset <= 180; offset += 20) {
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x, y: y - offset }] });
  }
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  await expect.poll(() => page.locator('#app-shell-scroll').evaluate((el) => el.scrollTop)).toBeGreaterThan(40);
  await expect(page.locator('[data-project-drag-preview]')).toHaveCount(0);
  expect(await ids(page)).toEqual(original);
});

test('touch cancellation abandons the move without expanding the project', async ({ page, isMobile }) => {
  test.skip(!isMobile);
  const original = await ids(page);
  const first = (await header(page, 0).boundingBox())!;
  const second = (await header(page, 1).boundingBox())!;
  const x = first.x + first.width / 2;
  const cdp = await page.context().newCDPSession(page);
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y: first.y + first.height / 2 }] });
  await expect(page.locator('[data-project-drag-preview]')).toBeVisible();
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x, y: second.y + second.height / 2 }] });
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchCancel', touchPoints: [] });
  await expect(page.locator('[data-project-drag-preview]')).toHaveCount(0);
  expect(await ids(page)).toEqual(original);
  await expect(rows(page).first().getByText('Conversation 1', { exact: true })).not.toBeVisible();
});

test('reduced motion disables pickup, keyboard movement, and neighbor animations', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.reload();
  await expect(rows(page)).toHaveCount(8);
  await header(page, 0).focus();
  await page.keyboard.press('Space', { delay: 80 });
  const preview = page.locator('[data-project-drag-preview]');
  await expect(preview).toBeVisible();
  await expectDragPosition(page, 1);
  await page.keyboard.press('ArrowDown');
  await expectDragPosition(page, 2);
  await expect.poll(() => rows(page).nth(1).evaluate((el) => getComputedStyle(el).transform)).toMatch(/-\d/);
  expect(await rows(page).nth(1).evaluate((el) => getComputedStyle(el).transitionDuration)).toBe('0s');
  expect(await preview.evaluate((el) => getComputedStyle(el).animationName)).toBe('none');
  expect(await preview.evaluate((el) => getComputedStyle(el.parentElement!).transitionDuration)).toBe('0s');
  await page.keyboard.press('Space');
  await expect.poll(() => ids(page)).toEqual(['project-1', 'project-0', 'project-2', 'project-3', 'project-4', 'project-5', 'project-6', 'project-7']);
});

test('another open page receives the saved order without reloading', async ({ page, context }) => {
  const other = await context.newPage();
  await other.goto('/e2e/project-order/fixture.html');
  await expect(rows(other)).toHaveCount(8);
  await header(page, 0).focus();
  await page.keyboard.press('Space', { delay: 80 });
  await expect(page.locator('[data-project-drag-preview]')).toBeVisible();
  await expectDragPosition(page, 1);
  await page.keyboard.press('ArrowDown');
  await expectDragPosition(page, 2);
  await expect.poll(() => rows(page).nth(1).evaluate((el) => getComputedStyle(el).transform)).toMatch(/-\d/);
  await page.keyboard.press('Space');
  await expect.poll(() => ids(other)).toEqual(['project-1', 'project-0', 'project-2', 'project-3', 'project-4', 'project-5', 'project-6', 'project-7']);
  await other.close();
});

test('while a finger holds a project, nothing can be selected; afterwards everything as before', async ({ page, isMobile, browserName }) => {
  test.skip(!isMobile, 'a finger');
  const row = header(page, 0);
  const box = (await row.boundingBox())!;
  const at = { x: box.x + box.width / 2, y: box.y + box.height / 2 };
  const selected = () => page.evaluate(() => {
    const selection = getSelection()!;
    selection.selectAllChildren(document.body);
    const text = selection.toString().replace(/\s+/g, ' ').trim();
    selection.removeAllRanges();
    return text;
  });
  const before = await selected();
  expect(before).toContain('Projects');
  // Something one types into, beside the list: iOS gives no focus to a field whose text cannot be selected.
  await page.evaluate(() => {
    const beside = document.body.appendChild(document.createElement('div'));
    beside.id = 'beside';
    beside.innerHTML = '<input><textarea class="select-text"></textarea><div contenteditable="true"><p>typed</p></div><p class="select-text">quoted</p>';
  });
  const beside = () => page.locator('#beside :is(input, textarea, p)').evaluateAll((elements) => (
    elements.map((element) => getComputedStyle(element).getPropertyValue('-webkit-user-select'))
  ));

  // Chromium takes a real touch and shows the name that then lies under the finger. WebKit takes
  // none here, so it hears the press alone and answers for what can be selected.
  const cdp = browserName === 'chromium' ? await page.context().newCDPSession(page) : null;
  const press = (type: string) => row.evaluate((element, { type, at }) => element.dispatchEvent(new PointerEvent(type, {
    bubbles: true, cancelable: true, pointerId: 2, pointerType: 'touch', button: 0, isPrimary: true, clientX: at.x, clientY: at.y,
  })), { type, at });
  if (cdp) {
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [at] });
    const preview = page.locator('[data-project-drag-preview]');
    await expect(preview).toHaveText('Avibe');
  } else {
    await press('pointerdown');
  }
  expect(await beside()).toEqual(['text', 'text', 'text', 'none']);
  await page.evaluate(() => document.getElementById('beside')!.remove());
  expect(await selected()).toBe('');
  if (cdp) await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  else await press('pointerup');
  // The page also says "Dropped Avibe." now.
  await expect.poll(selected).toContain(before);
});
