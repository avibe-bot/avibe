import { expect, test, type Locator, type Page } from '@playwright/test';

const cursorOf = (locator: Locator) => locator.evaluate((el) => getComputedStyle(el).cursor);
const isWindowDragging = (page: Page) => page.evaluate(() => document.documentElement.hasAttribute('data-dragging'));
const translateOf = (locator: Locator) => locator.evaluate((el) => getComputedStyle(el).translate);

async function dispatchSyntheticTouch(
  target: Locator,
  type: 'touchstart' | 'touchmove' | 'touchend',
  x: number,
  y: number,
) {
  await target.evaluate((el, args) => {
    const point = {
      identifier: 1,
      target: el,
      clientX: args.x,
      clientY: args.y,
      pageX: args.x,
      pageY: args.y,
    };
    const event = new Event(args.type, { bubbles: true, cancelable: true });
    Object.defineProperties(event, {
      clientX: { value: args.x },
      clientY: { value: args.y },
      touches: { value: args.type === 'touchend' ? [] : [point] },
      targetTouches: { value: args.type === 'touchend' ? [] : [point] },
      changedTouches: { value: [point] },
    });
    el.dispatchEvent(event);
  }, { type, x, y });
}

test.describe('Model Hub drag handles and global drag cursor (desktop)', () => {
  test.skip(({ isMobile }) => isMobile, 'desktop mouse drag and cursor checks');

  test('RouteChainDialog: drag by the number and by the empty row edge, Escape cancels, cursor is grab/grabbing', async ({ page }) => {
    await page.goto('/e2e/model-provider/fixture.html?view=drag&surface=route');
    const dialog = page.locator('[role="dialog"]');
    const hops = dialog.locator('.model-hub-route-list .model-hub-route-hop');
    await expect(hops).toHaveCount(3);
    const hopNames = () => hops.locator('.model-hub-route-hop-name').allTextContents();
    expect(await hopNames()).toEqual(['Alpha', 'Beta', 'Gamma']);

    const firstHandle = hops.nth(0).locator('[data-drag-handle]');
    const firstOrdinal = hops.nth(0).locator('.model-hub-route-ordinal');
    const firstName = hops.nth(0).locator('.model-hub-route-hop-name');
    const saveButton = dialog.getByRole('button', { name: 'Save', exact: true });

    expect(await cursorOf(firstHandle)).toBe('grab');
    expect(await cursorOf(firstOrdinal)).toBe('grab');
    expect(await cursorOf(firstName)).not.toBe('grab');

    // Drag row 0 by its ordinal number down onto row 2.
    const ordinalBox = (await firstOrdinal.boundingBox())!;
    const thirdRowBox = (await hops.nth(2).boundingBox())!;
    await page.mouse.move(ordinalBox.x + ordinalBox.width / 2, ordinalBox.y + ordinalBox.height / 2);
    await page.mouse.down();
    await page.mouse.move(ordinalBox.x + ordinalBox.width / 2, thirdRowBox.y + thirdRowBox.height / 2, { steps: 10 });

    await expect.poll(() => isWindowDragging(page)).toBe(true);
    expect(await cursorOf(firstHandle)).toBe('grabbing');
    expect(await cursorOf(saveButton)).toBe('grabbing');

    await page.mouse.up();
    await expect.poll(() => isWindowDragging(page)).toBe(false);
    await expect(page.locator('.model-hub-drag-overlay')).toHaveCount(0);
    await expect.poll(hopNames).toEqual(['Beta', 'Gamma', 'Alpha']);
    await expect(saveButton).toBeEnabled();

    // Drag new row 0 by the empty left edge inside the row padding (outside dots and number).
    const row0Box = (await hops.nth(0).boundingBox())!;
    const row1Box = (await hops.nth(1).boundingBox())!;
    const edgeX = row0Box.x + 2;
    const edgeY = row0Box.y + row0Box.height / 2;
    const hitIsHandle = await page.evaluate(({ x, y }) => Boolean(document.elementFromPoint(x, y)?.closest('[data-drag-handle]')), { x: edgeX, y: edgeY });
    expect(hitIsHandle).toBe(true);
    await page.mouse.move(edgeX, edgeY);
    await page.mouse.down();
    await page.mouse.move(edgeX, row1Box.y + row1Box.height / 2, { steps: 10 });
    await expect.poll(() => isWindowDragging(page)).toBe(true);
    await page.mouse.up();
    await expect.poll(() => isWindowDragging(page)).toBe(false);
    await expect(page.locator('.model-hub-drag-overlay')).toHaveCount(0);
    await expect.poll(hopNames).toEqual(['Gamma', 'Beta', 'Alpha']);

    // Pressing Escape mid-drag keeps the dialog open, restores order, and clears data-dragging.
    const startBox = (await hops.nth(0).locator('.model-hub-route-ordinal').boundingBox())!;
    const endBox = (await hops.nth(2).boundingBox())!;
    await page.mouse.move(startBox.x + startBox.width / 2, startBox.y + startBox.height / 2);
    await page.mouse.down();
    await page.mouse.move(startBox.x + startBox.width / 2, endBox.y + endBox.height / 2, { steps: 8 });
    await expect.poll(() => isWindowDragging(page)).toBe(true);
    await page.keyboard.press('Escape');
    await expect.poll(() => isWindowDragging(page)).toBe(false);
    await page.mouse.up();
    await expect(dialog).toBeVisible();
    await expect(page.locator('.model-hub-drag-overlay')).toHaveCount(0);
    expect(await hopNames()).toEqual(['Gamma', 'Beta', 'Alpha']);
  });

  test('SourceOrderDrawer: drag by number and empty edge commits once on drop', async ({ page }) => {
    await page.goto('/e2e/model-provider/fixture.html?view=drag&surface=order');
    const dialog = page.locator('[role="dialog"]');
    const rows = dialog.locator('.model-hub-order-row--ordered');
    await expect(rows).toHaveCount(3);
    const names = () => rows.locator('.model-hub-order-name').allTextContents();
    expect(await names()).toEqual(['Alpha', 'Beta', 'Gamma']);

    const saveButton = dialog.getByRole('button', { name: 'Save default routing', exact: true });
    await expect(saveButton).toBeDisabled();

    // Drag row 0 by its ordinal number across row 1 onto row 2; Save stays disabled until drop.
    const ordinal = rows.nth(0).locator('.model-hub-order-ordinal');
    expect(await cursorOf(ordinal)).toBe('grab');
    const startBox = (await ordinal.boundingBox())!;
    const row2Box = (await rows.nth(2).boundingBox())!;
    await page.mouse.move(startBox.x + startBox.width / 2, startBox.y + startBox.height / 2);
    await page.mouse.down();
    await page.mouse.move(startBox.x + startBox.width / 2, row2Box.y + row2Box.height / 2, { steps: 10 });
    await expect.poll(() => isWindowDragging(page)).toBe(true);
    await expect(saveButton).toBeDisabled();

    await page.mouse.up();
    await expect.poll(() => isWindowDragging(page)).toBe(false);
    await expect(page.locator('.model-hub-drag-overlay')).toHaveCount(0);
    await expect.poll(names).toEqual(['Beta', 'Gamma', 'Alpha']);
    await expect(saveButton).toBeEnabled();

    // Drag by empty left edge of row 0 (inside the border-radius, outside the grip dots) down onto row 1.
    const row0Box = (await rows.nth(0).boundingBox())!;
    const row1Box = (await rows.nth(1).boundingBox())!;
    await page.mouse.move(row0Box.x + 2, row0Box.y + row0Box.height / 2);
    await page.mouse.down();
    await page.mouse.move(row0Box.x + 2, row1Box.y + row1Box.height / 2, { steps: 10 });
    await expect.poll(() => isWindowDragging(page)).toBe(true);
    await page.mouse.up();
    await expect.poll(() => isWindowDragging(page)).toBe(false);
    await expect(page.locator('.model-hub-drag-overlay')).toHaveCount(0);
    await expect.poll(names).toEqual(['Gamma', 'Beta', 'Alpha']);
  });

  test('BackendModelCatalogDialog: grabbing cursor over text input during drag, default cursor when filtered, no handle on locked row', async ({ page }) => {
    await page.goto('/e2e/model-provider/fixture.html?view=drag&surface=catalog');
    const dialog = page.locator('[role="dialog"]');
    await expect(dialog).toBeVisible();

    const search = dialog.getByLabel('Search name or model ID');
    const lockedRow = dialog.locator('.model-hub-catalog-row--locked');
    const movableRows = dialog.locator('.model-hub-catalog-row:not(.model-hub-catalog-row--locked)');
    const movableHandles = movableRows.locator('[data-drag-handle]');
    await expect(movableHandles).toHaveCount(10);
    await expect(lockedRow.locator('[data-drag-handle]')).toHaveCount(0);
    expect(await cursorOf(lockedRow.locator('svg').first())).not.toBe('grab');
    expect(await cursorOf(movableHandles.nth(0))).toBe('grab');
    const searchCursorBefore = await cursorOf(search);
    expect(['text', 'auto']).toContain(searchCursorBefore);

    // Filtering disables handles and removes the grab hand.
    await search.fill('Model 1');
    await expect(movableHandles.first()).toBeDisabled();
    expect(await cursorOf(movableHandles.first())).toBe('default');
    await search.fill('');
    await expect(movableHandles).toHaveCount(10);

    // Dragging movable row 0 by its empty left edge turns the search text input's cursor into grabbing.
    const row0Box = (await movableRows.nth(0).boundingBox())!;
    const row2Box = (await movableRows.nth(2).boundingBox())!;
    await page.mouse.move(row0Box.x + 2, row0Box.y + row0Box.height / 2);
    await page.mouse.down();
    await page.mouse.move(row0Box.x + 2, row2Box.y + row2Box.height / 2, { steps: 10 });

    await expect.poll(() => isWindowDragging(page)).toBe(true);
    expect(await cursorOf(search)).toBe('grabbing');
    expect(await cursorOf(movableHandles.nth(0))).toBe('grabbing');

    await page.mouse.up();
    await expect.poll(() => isWindowDragging(page)).toBe(false);
    await expect(page.locator('.model-hub-drag-overlay')).toHaveCount(0);
    expect(await cursorOf(search)).toBe(searchCursorBefore);
    const firstThree = () => movableRows.locator('.model-hub-catalog-name')
      .evaluateAll((els) => els.slice(0, 3).map((el) => el.textContent));
    await expect.poll(firstThree).toEqual(['Model 2', 'Model 3', 'Model 1']);
  });
});

test.describe('Model Hub drag handles on phone sheet (touch scroll vs hold-to-drag)', () => {
  test.skip(({ isMobile }) => !isMobile, 'phone touch tests');

  async function openCatalogSheet(page: Page) {
    await page.goto('/e2e/model-provider/fixture.html?view=drag&surface=catalog');
    const sheet = page.locator('[role="dialog"]');
    await expect(sheet).toBeVisible();
    await expect.poll(() => sheet.evaluate((el) => el.getAnimations().length)).toBe(0);
    return sheet;
  }

  test('a finger moving immediately on the handle scrolls the list without starting a drag', async ({ page, browserName }) => {
    const sheet = await openCatalogSheet(page);
    const scroller = sheet.locator('.model-hub-catalog-scroll');
    const movableRows = sheet.locator('.model-hub-catalog-row:not(.model-hub-catalog-row--locked)');
    const movableHandles = movableRows.locator('[data-drag-handle]');
    await expect(movableHandles).toHaveCount(10);
    expect(await movableHandles.first().evaluate((el) => getComputedStyle(el).touchAction)).toBe('manipulation');

    const box = (await movableHandles.nth(1).boundingBox())!;
    const x = box.x + box.width / 2;
    const y = box.y + box.height / 2;
    if (browserName === 'chromium') {
      const cdp = await page.context().newCDPSession(page);
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] });
      for (let dy = 24; dy <= 216; dy += 24) {
        await cdp.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x, y: y - dy }] });
      }
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
      await expect.poll(() => scroller.evaluate((el) => el.scrollTop)).toBeGreaterThan(40);
    } else {
      await dispatchSyntheticTouch(movableHandles.nth(1), 'touchstart', x, y);
      await dispatchSyntheticTouch(movableHandles.nth(1), 'touchmove', x, y - 40);
      await dispatchSyntheticTouch(movableHandles.nth(1), 'touchend', x, y - 40);
    }
    expect(await isWindowDragging(page)).toBe(false);
    const firstModel = await movableRows.locator('.model-hub-catalog-name').first().textContent();
    expect(firstModel).toBe('Model 1');
  });

  test('a finger resting on the handle picks up the row without pulling the sheet; moving down at once pulls the sheet', async ({ page, browserName }) => {
    const sheet = await openCatalogSheet(page);
    const movableRows = sheet.locator('.model-hub-catalog-row:not(.model-hub-catalog-row--locked)');
    const handle0 = movableRows.nth(0).locator('[data-drag-handle]');
    const row0Box = (await handle0.boundingBox())!;
    const row1Box = (await movableRows.nth(1).boundingBox())!;
    const x = row0Box.x + row0Box.width / 2;
    const startY = row0Box.y + row0Box.height / 2;
    const endY = row1Box.y + row1Box.height / 2;

    const shiftedUp = () => movableRows.nth(1).evaluate((el) => {
      const transform = getComputedStyle(el).transform;
      return transform === 'none' ? 0 : new DOMMatrixReadOnly(transform).m42;
    });

    if (browserName === 'chromium') {
      const cdp = await page.context().newCDPSession(page);
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y: startY }] });
      await expect.poll(() => isWindowDragging(page)).toBe(true);
      for (let i = 1; i <= 6; i += 1) {
        await page.waitForTimeout(16);
        const y = Math.round(startY + ((endY - startY) * i) / 6);
        await cdp.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x, y }] });
      }
      expect(await translateOf(sheet)).toMatch(/^(none|0px)$/);
      await expect.poll(shiftedUp).toBeLessThan(-row1Box.height / 2);
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    } else {
      await dispatchSyntheticTouch(handle0, 'touchstart', x, startY);
      await expect.poll(() => isWindowDragging(page)).toBe(true);
      for (let i = 1; i <= 6; i += 1) {
        await page.waitForTimeout(16);
        const y = Math.round(startY + ((endY - startY) * i) / 6);
        await dispatchSyntheticTouch(handle0, 'touchmove', x, y);
      }
      expect(await translateOf(sheet)).toMatch(/^(none|0px)$/);
      await expect.poll(shiftedUp).toBeLessThan(-row1Box.height / 2);
      await dispatchSyntheticTouch(handle0, 'touchend', x, endY);
    }

    await expect.poll(() => isWindowDragging(page)).toBe(false);
    await expect(page.locator('.model-hub-drag-overlay')).toHaveCount(0);
    await expect(sheet).toBeVisible();
    const firstThree = () => movableRows.locator('.model-hub-catalog-name')
      .evaluateAll((els) => els.slice(0, 3).map((el) => el.textContent));
    await expect.poll(firstThree).toEqual(['Model 2', 'Model 1', 'Model 3']);

    // Now swipe down immediately from the handle at scrollTop=0: sheet dismisses as today.
    const sheetHeight = (await sheet.boundingBox())!.height;
    const freshBox = (await movableRows.nth(0).locator('[data-drag-handle]').boundingBox())!;
    const sx = freshBox.x + freshBox.width / 2;
    const sy = freshBox.y + freshBox.height / 2;
    const pull = Math.round(sheetHeight * 0.45);
    if (browserName === 'chromium') {
      const cdp = await page.context().newCDPSession(page);
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x: sx, y: sy }] });
      for (let i = 1; i <= 6; i += 1) {
        await page.waitForTimeout(16);
        await cdp.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x: sx, y: sy + Math.round((pull * i) / 6) }] });
      }
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    } else {
      const freshHandle = movableRows.nth(0).locator('[data-drag-handle]');
      await dispatchSyntheticTouch(freshHandle, 'touchstart', sx, sy);
      for (let i = 1; i <= 6; i += 1) {
        await page.waitForTimeout(16);
        await dispatchSyntheticTouch(freshHandle, 'touchmove', sx, sy + Math.round((pull * i) / 6));
      }
      await dispatchSyntheticTouch(freshHandle, 'touchend', sx, sy + pull);
    }
    expect(await isWindowDragging(page)).toBe(false);
    await expect(sheet).toHaveCount(0);
  });
});
