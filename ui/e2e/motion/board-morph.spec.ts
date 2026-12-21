// Real-browser CSSOM style cleanup regression for the 现场 pull-open morph.
// Chromium Blink marks `style` attributes lazily dirty after clearing CSSOM properties;
// without synchronizing before `removeAttribute('style')`, empty `style=""` attributes
// remain on [data-live-m] nodes at rest after open/close flights.
import { expect, test, type Page } from '@playwright/test';

// Disable Playwright's trace DOM-snapshot recorder for this spec: serializing DOM attributes
// between frames synchronizes Blink's lazy `style_attribute_is_dirty_` flag and masks the bug.
test.use({ trace: 'off' });

const MORPH_CLEAN_SELECTOR = [
  '[data-live-m]',
  '[data-live-plate]',
  '[data-live-mbg]',
  '[data-live-layer]',
  '[data-live-layer-slot]',
  '[data-live-handle-bar]',
  '[data-live-backdrop]',
].join(', ');

async function inspectRestDom(page: Page) {
  return page.evaluate((selector) => {
    const root = document.querySelector<HTMLElement>('[data-live-page]');
    if (!root) return null;
    const emptyStyleAttrs = Array.from(root.querySelectorAll<HTMLElement>('[style]'))
      .filter((el) => (el.getAttribute('style') ?? '').trim() === '')
      .map((el) => el.getAttribute('data-live-m') ?? el.getAttribute('data-live-layer') ?? el.tagName);
    const morphStyleAttrs = Array.from(root.querySelectorAll<HTMLElement>(selector))
      .filter((el) => el.hasAttribute('style') || el.style.length > 0)
      .map(
        (el) =>
          `${el.tagName}[${el.getAttribute('data-live-m') ?? el.getAttribute('data-live-layer') ?? el.getAttribute('data-live-plate')}]=${JSON.stringify(el.getAttribute('style'))}`,
      );
    const scroller = root.querySelector<HTMLElement>('[data-live-scroller]');
    return {
      state: root.getAttribute('data-state'),
      platesChildren: root.querySelector('[data-live-plates]')?.children.length ?? -1,
      handleLayerChildren: root.querySelector('[data-live-handle-layer]')?.children.length ?? -1,
      emptyStyleAttrs,
      morphStyleAttrs,
      scrollerHasStyleAttr: scroller ? scroller.hasAttribute('style') : false,
    };
  }, MORPH_CLEAN_SELECTOR);
}

test('leaves zero empty style="" or morph inline styles at rest after open and close flights', async ({
  page,
  isMobile,
}) => {
  await page.route('**/api/**', (route) =>
    route.fulfill({ status: 503, json: { error: 'No backend in this fixture' } }),
  );
  const frame = isMobile ? 'board/board-shipped/phone-closed' : 'board/board-shipped/desktop-closed';
  await page.goto(`/design.html?frame=${encodeURIComponent(frame)}&theme=light&lang=zh`);

  const livePage = page.locator('[data-live-page]');
  await expect(livePage).toHaveAttribute('data-state', 'closed');
  await expect(page.locator('[data-live-handle="closed"]')).toBeVisible();

  await page.locator('[data-live-handle="closed"]').click();
  await expect(livePage).toHaveAttribute('data-state', 'open', { timeout: 5000 });
  const afterOpen = await inspectRestDom(page);
  expect(afterOpen).toEqual({
    state: 'open',
    platesChildren: 0,
    handleLayerChildren: 0,
    emptyStyleAttrs: [],
    morphStyleAttrs: [],
    scrollerHasStyleAttr: false,
  });

  await page.locator('[data-live-handle="open"]').click();
  await expect(livePage).toHaveAttribute('data-state', 'closed', { timeout: 5000 });
  const afterClose = await inspectRestDom(page);
  expect(afterClose).toEqual({
    state: 'closed',
    platesChildren: 0,
    handleLayerChildren: 0,
    emptyStyleAttrs: [],
    morphStyleAttrs: [],
    scrollerHasStyleAttr: false,
  });
});

test('closes a tall summary board when flicking UP on the open handle even when closedHandleTop > openHandleTop', async ({
  page,
  isMobile,
}) => {
  await page.route('**/api/**', (route) =>
    route.fulfill({ status: 503, json: { error: 'No backend in this fixture' } }),
  );
  if (!isMobile) {
    await page.setViewportSize({ width: 1440, height: 900 });
  }
  const frame = isMobile ? 'board/board-shipped/phone-tall' : 'board/board-shipped/desktop-tall';
  await page.goto(`/design.html?frame=${encodeURIComponent(frame)}&theme=light&lang=zh`);

  const livePage = page.locator('[data-live-page]');
  await expect(livePage).toHaveAttribute('data-state', 'closed');

  const closedHandle = page.locator('[data-live-layer="glance"] [data-live-handle="closed"]');
  const closedTop = await closedHandle.evaluate((el) => Math.round(el.getBoundingClientRect().top));

  // Open without scrolling the page (keyboard synthetic click detail=0) so closedHandleTop stays below openHandleTop.
  await closedHandle.evaluate((el) => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, detail: 0 }));
  });
  await expect(livePage).toHaveAttribute('data-state', 'open', { timeout: 5000 });

  const openHandle = page.locator('[data-live-layer="board"] [data-live-handle="open"]');
  await expect(openHandle).toBeVisible();
  const obox = await openHandle.boundingBox();
  expect(obox).not.toBeNull();
  // Confirm the tall-summary precondition: closed handle sits below the open pill in viewport coordinates.
  expect(closedTop).toBeGreaterThan(Math.round(obox!.y));

  // Real pointer flick UP on the open 「收起」 handle must close the board cleanly.
  const cx = obox!.x + obox!.width / 2;
  const cy = obox!.y + obox!.height / 2;
  await page.mouse.move(cx, cy);
  await page.mouse.down();
  await page.mouse.move(cx, cy - 60, { steps: 3 });
  await page.mouse.move(cx, cy - 160, { steps: 3 });
  await page.mouse.up();

  await expect(livePage).toHaveAttribute('data-state', 'closed', { timeout: 5000 });
  const afterClose = await inspectRestDom(page);
  expect(afterClose).toEqual({
    state: 'closed',
    platesChildren: 0,
    handleLayerChildren: 0,
    emptyStyleAttrs: [],
    morphStyleAttrs: [],
    scrollerHasStyleAttr: false,
  });
});

test('preserves real plate surfaces, sheen, and Strip picked-cell computed styles during a scrolled phone no-pair flight', async ({
  page,
  isMobile,
}) => {
  test.skip(!isMobile, 'scrolled phone no-pair flight applies to mobile viewport only');
  await page.route('**/api/**', (route) =>
    route.fulfill({ status: 503, json: { error: 'No backend in this fixture' } }),
  );
  await page.goto(
    `/design.html?frame=${encodeURIComponent('board/board-shipped/phone-tall')}&theme=light&lang=zh`,
  );

  const livePage = page.locator('[data-live-page]');
  await expect(livePage).toHaveAttribute('data-state', 'closed');

  const readSurfaceStyles = () =>
    page.evaluate(() => {
      const root = document.querySelector<HTMLElement>('[data-live-page]');
      const sheet = root?.querySelector<HTMLElement>('[data-live-layer="glance"] [data-live-plate="sheet"]');
      const botPlate = root?.querySelector<HTMLElement>('[data-live-layer="glance"] [data-live-plate^="bot:"]');
      const sheen = root?.querySelector<HTMLElement>('[data-live-layer="glance"] [data-live-plate-sheen]');
      const pickedCell = root?.querySelector<HTMLElement>('[data-live-layer="board"] [data-live-mbg]');
      const sheetCs = sheet ? getComputedStyle(sheet) : null;
      const botCs = botPlate ? getComputedStyle(botPlate) : null;
      const sheenCs = sheen ? getComputedStyle(sheen) : null;
      const pickedCs = pickedCell ? getComputedStyle(pickedCell) : null;
      return {
        state: root?.getAttribute('data-state') ?? null,
        noPair: root?.getAttribute('data-no-pair') ?? null,
        plateCount: root?.querySelectorAll('.live-morph-plate').length ?? 0,
        sheetBoxShadow: sheetCs?.boxShadow ?? null,
        botBgColor: botCs?.backgroundColor ?? null,
        botBgImage: botCs?.backgroundImage ?? null,
        sheenOpacity: sheenCs?.opacity ?? null,
        pickedBgImage: pickedCs?.backgroundImage ?? null,
        pickedBoxShadow: pickedCs?.boxShadow ?? null,
      };
    });

  // Scroll the tall summary so its head strip is above the viewport and closed handle sits mid-screen.
  await page.evaluate(() => {
    const main = document.querySelector<HTMLElement>('#app-shell-scroll');
    const handle = document.querySelector<HTMLElement>('[data-live-handle="closed"]');
    if (!main || !handle) return;
    main.scrollTop = Math.max(0, Math.round(handle.getBoundingClientRect().top - 450));
  });

  const before = await readSurfaceStyles();
  expect(before.sheetBoxShadow).not.toBeNull();
  expect(before.sheetBoxShadow).not.toBe('none');
  expect(before.botBgColor).not.toBeNull();
  expect(before.botBgColor !== 'rgba(0, 0, 0, 0)' || before.botBgImage !== 'none').toBe(true);
  expect(before.sheenOpacity).not.toBeNull();
  expect(Number(before.sheenOpacity)).toBeGreaterThan(0);
  expect(before.pickedBgImage).not.toBeNull();
  expect(before.pickedBgImage).not.toBe('none');
  expect(before.pickedBoxShadow).not.toBeNull();
  expect(before.pickedBoxShadow).not.toBe('none');

  const handleBox = await page.locator('[data-live-handle="closed"]').boundingBox();
  expect(handleBox).not.toBeNull();
  const cx = handleBox!.x + handleBox!.width / 2;
  const cy = handleBox!.y + handleBox!.height / 2;

  await page.mouse.move(cx, cy);
  await page.mouse.down();
  await page.mouse.move(cx, cy + 80, { steps: 6 });

  const mid = await readSurfaceStyles();
  expect(mid.state).toBe('morph');
  expect(mid.noPair).toBe('true');
  expect(mid.plateCount).toBe(1);
  // Real plate surfaces, sheen, and Strip picked-cell styles must remain intact (not stripped to none/transparent/0).
  expect(mid.sheetBoxShadow).toBe(before.sheetBoxShadow);
  expect(mid.botBgColor).toBe(before.botBgColor);
  expect(mid.botBgImage).toBe(before.botBgImage);
  expect(mid.sheenOpacity).toBe(before.sheenOpacity);
  expect(mid.pickedBgImage).toBe(before.pickedBgImage);
  expect(mid.pickedBoxShadow).toBe(before.pickedBoxShadow);

  // Drag past 0.5 and release -> settles open cleanly with zero leftover morph styles.
  await page.mouse.move(cx, cy + 260, { steps: 6 });
  await page.mouse.up();
  await expect(livePage).toHaveAttribute('data-state', 'open', { timeout: 5000 });
  expect(await livePage.getAttribute('data-no-pair')).toBeNull();
  const afterOpen = await inspectRestDom(page);
  expect(afterOpen).toEqual({
    state: 'open',
    platesChildren: 0,
    handleLayerChildren: 0,
    emptyStyleAttrs: [],
    morphStyleAttrs: [],
    scrollerHasStyleAttr: false,
  });
});
