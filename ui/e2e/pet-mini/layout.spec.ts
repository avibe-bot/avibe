import { expect, test } from '@playwright/test';

// Two Vibey clicks closer than this are a double-click, which opens the
// conversation in Avibe (#3057); separate clicks wait it out.
const DOUBLE_CLICK_GAP = 500;

for (const theme of ['light', 'dark']) {
  for (const lang of ['en', 'zh']) {
    test(`collapsed bubble spacing and action copy (${theme}, ${lang})`, async ({ page }) => {
      await page.goto(`/e2e/pet-mini/fixture.html?scenario=personal&lang=${lang}&queued=1`);
      await page.evaluate((theme) => { document.documentElement.dataset.theme = theme; }, theme);
      await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
      // The bubble's slot opens a frame after the stack; settle its entrance too.
      await expect(bubbleShown(page)).toBeVisible();
      await expect(page.locator('.pet-mini-stage')).toHaveCSS('color', theme === 'dark' ? 'rgb(255, 255, 255)' : 'rgb(23, 23, 28)');
      await page.evaluate(async () => {
        await Promise.all(document.getAnimations()
          .filter((animation) => animation.effect?.getTiming().iterations !== Infinity)
          .map((animation) => animation.finished.catch(() => {})));
      });
      const gap = await page.evaluate(() =>
        document.querySelector('.pet-mini-reply-bubble')!.getBoundingClientRect().top
        - document.querySelector('.pet-mini-collapsed')!.getBoundingClientRect().bottom);
      expect(gap).toBeGreaterThanOrEqual(13);
      expect(gap).toBeLessThanOrEqual(15);
      await expect(page.locator('.pet-mini-reply-toggle')).not.toContainText(/已回复：|Replied:/);
      await expect(page.locator('.pet-mini-reply-toggle')).toContainText('我会帮你');
      await page.locator('.pet-mini-collapsed').click();
      const stop = page.locator('.pet-mini-stop').first();
      await expect(stop).toHaveAttribute('aria-label', lang === 'zh' ? /^停止：.+/ : /^Stop: .+/);
      await stop.click();
      await expect(stop).toHaveAttribute('aria-label', lang === 'zh' ? '停止？' : 'Stop?');
      expect(await page.evaluate(() => window.petFixtureStops)).toEqual([]);
    });
  }
}

test('an unmounted surface releases desktop input and a remount reports fresh regions', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html');
  await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
  await expect.poll(() => page.evaluate(() => window.petLayoutHitRegions.length)).toBeGreaterThan(0);
  // Unmount during the reporter's motion window, as an authorization recheck
  // does. Queued animation/observer work must not reinstall invisible regions.
  await page.locator('.pet-mini-collapsed').click();
  await page.evaluate(() => window.setPetLayoutVisible(false));
  await expect(page.locator('.pet-mini-avatar-button')).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => window.petLayoutHitRegions)).toEqual([]);
  await page.evaluate(() => new Promise<void>((resolve, reject) => {
    const until = performance.now() + 600;
    const check = () => {
      if (window.petLayoutHitRegions.length) reject(new Error('Unmounted pet reclaimed desktop input'));
      else if (performance.now() >= until) resolve();
      else requestAnimationFrame(check);
    };
    requestAnimationFrame(check);
  }));
  await page.evaluate(() => window.setPetLayoutVisible(true));
  await expect(page.locator('.pet-mini-avatar-button')).toBeVisible();
  await expect.poll(() => page.evaluate(() => {
    const avatar = document.querySelector('.pet-mini-avatar-button')!.getBoundingClientRect();
    const x = avatar.left + avatar.width / 2, y = avatar.top + avatar.height / 2;
    return window.petLayoutHitRegions.some((rect) =>
      x >= rect.x && x < rect.x + rect.width && y >= rect.y && y < rect.y + rect.height);
  })).toBe(true);
});

for (const main of [true, false]) {
  for (const layers of [1, 3, 5]) {
    test(`collapsed layers follow the front height (main=${main}, layers=${layers})`, async ({ page }) => {
      const errors: string[] = [];
      page.on('pageerror', (error) => errors.push(error.message));
      await page.goto(`/e2e/pet-mini/fixture.html?main=${main}&layers=${layers}&queued=1`);
      const renderedLayers = Math.min(layers, 3);
      await expect(page.locator('.pet-mini-layer')).toHaveCount(renderedLayers);
      // Wait for the real CSS entrance before measuring its transformed bounds.
      await page.locator('.pet-mini-swap').evaluate(async (node) => {
        await Promise.all(node.getAnimations().map((animation) => animation.finished));
      });
      const bounds = await page.locator('.pet-mini-collapsed').evaluate((stack) => {
        const front = stack.querySelector('.pet-mini-front')!.getBoundingClientRect();
        const backs = Array.from(stack.querySelectorAll('.pet-mini-layer'), (layer) => layer.getBoundingClientRect().toJSON());
        return { stack: stack.getBoundingClientRect().toJSON(), front: front.toJSON(), backs };
      });
      expect(bounds.stack.height).toBeCloseTo(bounds.front.height + renderedLayers * 9, 1);
      expect(bounds.backs.at(-1)!.bottom - bounds.front.bottom).toBeCloseTo(renderedLayers * 9, 1);
      for (const [index, layer] of bounds.backs.entries()) {
        expect(layer.height).toBeCloseTo(bounds.front.height, 1);
        expect(layer.bottom - bounds.front.bottom).toBeCloseTo((index + 1) * 9, 1);
      }
      const avatar = await page.locator('.pet-mini-avatar-button').boundingBox();
      await page.locator('.pet-mini-collapsed').click();
      await expect(page.locator('.pet-mini-scroll')).toBeVisible();
      await page.locator('.pet-mini-swap').evaluate(async (node) => {
        await Promise.all(node.getAnimations().map((animation) => animation.finished));
      });
      expect(await page.locator('.pet-mini-panel').evaluate((node) => getComputedStyle(node).backgroundColor)).toBe('rgba(0, 0, 0, 0)');
      // Consume the actual reporter's output at its transport boundary. The
      // native poller must receive the card's rectangle but no inter-card gap.
      await expect.poll(() => page.evaluate(() => {
        const [first, second] = Array.from(document.querySelectorAll('.pet-mini-card'), (node) => node.getBoundingClientRect());
        const covers = (x: number, y: number) => window.petLayoutHitRegions.some((rect) => x >= rect.x && x < rect.x + rect.width && y >= rect.y && y < rect.y + rect.height);
        const x = (first.left + first.right) / 2;
        return { card: covers(x, (first.top + first.bottom) / 2), gap: covers(x, (first.bottom + second.top) / 2) };
      })).toEqual({ card: true, gap: false });
      // A long nowrap title and long detail must remain inside the fixed list.
      const widths = await page.locator('.pet-mini-scroll').evaluate((scroll) => ({
        client: scroll.clientWidth, content: scroll.scrollWidth,
        cards: Array.from(scroll.querySelectorAll('.pet-mini-card'), (card) => card.getBoundingClientRect().width),
      }));
      expect(widths.content).toBe(widths.client);
      expect(widths.cards.every((width) => width <= widths.client)).toBe(true);
      if (main) await page.locator('.pet-mini-reply-toggle').click();
      expect(await page.locator('.pet-mini-avatar-button').boundingBox()).toEqual(avatar);
      expect(errors).toEqual([]);
    });
  }
}

for (const cards of [2, 4, 20]) {
  test(`caps collapsed layers for ${cards} cards`, async ({ page }) => {
    await page.goto(`/e2e/pet-mini/fixture.html?activities=${cards}&layers=1`);
    await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
    await expect(page.locator('.pet-mini-layer')).toHaveCount(Math.min(cards - 1, 3));
    await expect(page.locator('.pet-mini-collapsed')).toHaveAttribute(
      'aria-label',
      `Expand ${cards} conversation cards`,
    );
  });
}

// One card is never a stack; see "one card is always drawn in full".
for (const cards of [2, 12, 120]) {
  test(`shows the collapsed count for ${cards} cards`, async ({ page }) => {
    await page.goto(`/e2e/pet-mini/fixture.html?activities=${cards}&layers=1`);
    await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
    const displayCount = cards > 99 ? '99+' : String(cards);
    await expect(page.locator('.pet-mini-stack-count')).toHaveText(`${displayCount} items`);
    await expect(page.locator('.pet-mini-collapsed')).toHaveAttribute(
      'aria-label',
      `Expand ${displayCount} conversation cards`,
    );
  });
}

for (const theme of ['light', 'dark']) {
  for (const cards of [2, 4, 20]) {
    test(`captures collapsed stack count (${theme}, ${cards} cards)`, async ({ page }, testInfo) => {
      await page.goto(`/e2e/pet-mini/fixture.html?activities=${cards}&layers=1`);
      await page.evaluate((theme) => { document.documentElement.dataset.theme = theme; }, theme);
      await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
      await page.locator('.pet-mini-swap').evaluate(async (node) => {
        await Promise.all(node.getAnimations().map((animation) => animation.finished));
      });
      await page.screenshot({ path: testInfo.outputPath(`collapsed-${theme}-${cards}.png`), scale: 'css', animations: 'disabled' });
    });
  }
}

test('no mini surface casts a shadow the transparent window would clip', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?main=true&layers=2&sessions=4&queued=1');
  await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
  // Every mini rule, rendered or not (input bubble, marquee, setup card): the
  // window clips a shadow to a visible box while content moves.
  const ruleShadows = await page.evaluate(() => {
    const found: string[] = [];
    const visit = (rules: CSSRuleList) => {
      for (const rule of Array.from(rules)) {
        if (rule instanceof CSSStyleRule && rule.selectorText.includes('pet-mini')) {
          const value = rule.style.boxShadow || rule.style.filter;
          if (value && value !== 'none') found.push(`${rule.selectorText}: ${value}`);
        }
        if ('cssRules' in rule) visit((rule as CSSGroupingRule).cssRules);
      }
    };
    for (const sheet of Array.from(document.styleSheets)) visit(sheet.cssRules);
    return found;
  });
  expect(ruleShadows).toEqual([]);
  const shadowed = () => page.evaluate(() => Array.from(document.querySelectorAll<HTMLElement>('.pet-mini-stage *'))
    .filter((node) => getComputedStyle(node).boxShadow !== 'none')
    .map((node) => node.className.toString()));
  expect(await shadowed()).toEqual([]);
  await page.locator('.pet-mini-collapsed').click();
  await page.locator('.pet-mini-reply-toggle').click();
  await expect(page.getByRole('button', { name: 'Switch session' })).toHaveCount(0);
  expect(await shadowed()).toEqual([]);
});

test('Vibey and its dock are reported as the hover zone, and a shell hover shows the dock', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?main=true&layers=0');
  const dock = page.locator('.pet-mini-dock');
  await expect(page.locator('.pet-mini-avatar-button')).toBeVisible();
  await expect.poll(() => page.evaluate(() => {
    const avatar = document.querySelector('.pet-mini-avatar-button')!.getBoundingClientRect();
    const x = avatar.left + avatar.width / 2, y = avatar.top + avatar.height / 2;
    return window.petLayoutHitRegions.filter((rect) => rect.hover).some((rect) =>
      x >= rect.x && x < rect.x + rect.width && y >= rect.y && y < rect.y + rect.height);
  })).toBe(true);
  // Cards take the mouse but are not part of the hover zone.
  await expect(page.locator('.pet-mini-card')).toBeVisible();
  await expect.poll(() => page.evaluate(() => {
    const card = document.querySelector('.pet-mini-card')?.getBoundingClientRect();
    if (!card) return null;
    const x = card.left + card.width / 2, y = card.top + card.height / 2;
    return window.petLayoutHitRegions.some((rect) => rect.hover && x >= rect.x && x < rect.x + rect.width && y >= rect.y && y < rect.y + rect.height);
  })).toBe(false);
  // The macOS shell reports hover itself: an unfocused window's webview gets none.
  await page.mouse.move(0, 0);
  await expect(dock).toHaveCSS('opacity', '0');
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('avibe:pet-hover', { detail: { hover: true } })));
  await expect(dock).toHaveCSS('opacity', '1');
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('avibe:pet-hover', { detail: { hover: false } })));
  await expect(dock).toHaveCSS('opacity', '0');
});

for (const theme of ['light', 'dark']) {
  test(`dock active states use the hover surface (${theme})`, async ({ page }) => {
    await page.goto('/e2e/pet-mini/fixture.html?main=true&layers=0');
    await page.evaluate((theme) => { document.documentElement.dataset.theme = theme; }, theme);
    const dock = page.locator('.pet-mini-dock');
    await page.locator('.pet-mini-avatar-button').hover();
    await expect(dock).toHaveCSS('opacity', '1');
    const keyboard = dock.locator('button').last();
    await keyboard.click();
    await expect(keyboard).toHaveClass(/is-typing/);

    const typingSurface = await keyboard.evaluate((node) => getComputedStyle(node).backgroundColor);
    const typingColor = await keyboard.evaluate((node) => getComputedStyle(node).color);
    expect(typingSurface).not.toBe('rgb(255, 255, 255)');

    await keyboard.evaluate((node) => node.classList.remove('is-typing'));
    await keyboard.hover();
    const hoverSurface = await keyboard.evaluate((node) => getComputedStyle(node).backgroundColor);
    expect(typingSurface).toBe(hoverSurface);

    await keyboard.evaluate((node) => node.classList.add('is-listening'));
    const listeningSurface = await keyboard.evaluate((node) => getComputedStyle(node).backgroundColor);
    const listeningColor = await keyboard.evaluate((node) => getComputedStyle(node).color);
    const regularColor = await keyboard.evaluate((node) => {
      node.classList.remove('is-listening');
      return getComputedStyle(node).color;
    });
    expect(listeningSurface).toBe(hoverSurface);
    expect(typingColor).toBe(regularColor);
    expect(listeningColor).toBe(regularColor);
  });
}

test('the reply bubble names Vibey as written', async ({ page }) => {
  // An input waiting behind the turn holds the bubble on screen.
  await page.goto('/e2e/pet-mini/fixture.html?main=true&layers=0&queued=1');
  const eyebrow = page.locator('.pet-mini-bubble-speaker');
  await expect(eyebrow).toBeVisible();
  // Retry for the rendered text: visibility can pass before the speech slot opens.
  // innerText applies text-transform, so this is what the user reads.
  await expect(eyebrow).toContainText('Vibey', { useInnerText: true, timeout: 1000 });
});

test('expanded dismiss controls stay local to hover and focus', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&activities=2');
  await page.locator('.pet-mini-collapsed').click();
  await page.locator('.pet-mini-swap').evaluate(async (node) => {
    await Promise.all(node.getAnimations().map((animation) => animation.finished));
  });
  await page.mouse.move(0, 0);
  const cards = page.locator('.pet-mini-card');
  const dismisses = page.locator('.pet-mini-dismiss');
  await expect(cards).toHaveCount(2);
  await expect(dismisses).toHaveCount(2);
  const before = await cards.evaluateAll((nodes) => nodes.map((node) => node.getBoundingClientRect().toJSON()));
  for (const dismiss of await dismisses.all()) {
    await expect(dismiss).toHaveCSS('opacity', '0');
    await expect(dismiss).toHaveCSS('pointer-events', 'none');
  }

  await cards.nth(0).hover();
  expect(await cards.evaluateAll((nodes) => nodes.map((node) => node.getBoundingClientRect().toJSON()))).toEqual(before);
  await expect(dismisses.nth(0)).toHaveCSS('opacity', '1');
  await expect(dismisses.nth(0)).toHaveCSS('pointer-events', 'auto');
  await expect(dismisses.nth(1)).toHaveCSS('opacity', '0');
  await expect(dismisses.nth(1)).toHaveCSS('pointer-events', 'none');

  await page.mouse.move(0, 0);
  await cards.nth(1).locator('.pet-mini-card-reference').focus();
  await expect(dismisses.nth(0)).toHaveCSS('opacity', '0');
  await expect(dismisses.nth(1)).toHaveCSS('opacity', '1');
  await expect(dismisses.nth(1)).toHaveCSS('pointer-events', 'auto');
});

test.describe('expanded dismiss controls on touch', () => {
  test.use({ hasTouch: true });

  test('remain visible when hover is unavailable', async ({ page }) => {
    await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&activities=2');
    await page.locator('.pet-mini-collapsed').click();
    await expect(page.locator('.pet-mini-card')).toHaveCount(2);
    expect(await page.evaluate(() => matchMedia('(hover: none)').matches)).toBe(true);
    for (const dismiss of await page.locator('.pet-mini-dismiss').all()) {
      await expect(dismiss).toHaveCSS('opacity', '1');
      await expect(dismiss).toHaveCSS('pointer-events', 'auto');
    }
    await page.evaluate(() => window.dispatchEvent(new Event('blur')));
    await expect(page.locator('.pet-mini-dock')).toHaveCSS('opacity', '1');
    await expect(page.locator('.pet-mini-dock')).toHaveCSS('pointer-events', 'auto');
  });
});

for (const theme of ['light', 'dark']) {
  test(`captures expanded dismiss hover state (${theme})`, async ({ page }, testInfo) => {
    await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&activities=2');
    await page.evaluate((theme) => { document.documentElement.dataset.theme = theme; }, theme);
    await page.locator('.pet-mini-collapsed').click();
    await expect(page.locator('.pet-mini-card')).toHaveCount(2);
    await page.locator('.pet-mini-card').first().hover();
    await page.screenshot({ path: testInfo.outputPath(`expanded-dismiss-${theme}.png`), scale: 'css', animations: 'disabled' });
  });
}


test('attention leads the list and referencing sends only through the main composer', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal');
  await page.locator('.pet-mini-collapsed').click();
  const first = page.locator('.pet-mini-card').first();
  await expect(first).toHaveAttribute('data-session-id', 'ses_fixture_0');
  await expect(first).toHaveClass(/is-needs-input/);
  await first.getByRole('button', { name: 'Open in Avibe', exact: true }).click();
  await expect(page.getByRole('textbox')).toHaveCount(0);
  await first.locator('.pet-mini-card-reference').click();
  await expect(page.locator('.pet-mini-reference-chip')).toHaveCount(1);
  await expect(page.locator('.pet-mini-reply-bubble')).toHaveCount(0);
  await page.getByRole('textbox').fill('请总结进展');
  await page.evaluate(() => window.dispatchEvent(new Event('blur')));
  await expect(page.getByRole('textbox')).toHaveCount(0);
  await page.locator('.pet-mini-avatar-button').hover();
  await page.getByRole('button', { name: 'Type a message', exact: true }).click();
  await expect(page.getByRole('textbox')).toHaveValue('请总结进展');
  await expect(page.locator('.pet-mini-reference-chip')).toHaveCount(1);
  await page.getByRole('textbox').press('Enter');
  await expect.poll(() => page.evaluate(() => window.petFixtureSends)).toEqual([{
    sessionId: 'ses_main', payload: { text: '#<ses_fixture_0> 请总结进展', metadata: { input_surface: 'mini' }, content: { references: [{ kind: 'session', session_id: 'ses_fixture_0', title: '修复桌宠语音输入' }] } },
  }]);
  await expect(page.locator('.pet-mini-reply-bubble')).toBeVisible();
});

test('reply history and input remain within the fixed window with reduced motion', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&queued=1');
  await page.locator('.pet-mini-collapsed').click();
  const avatar = await page.locator('.pet-mini-avatar-button').boundingBox();
  await page.locator('.pet-mini-reply-toggle').click();
  await expect(page.locator('.pet-mini-detail')).toHaveClass(/is-open/);
  const history = await page.locator('.pet-mini-bubble-history').boundingBox();
  expect(history!.y).toBeGreaterThanOrEqual(0);
  expect(history!.y + history!.height).toBeLessThanOrEqual(600);
  expect(await page.locator('.pet-mini-avatar-button').boundingBox()).toEqual(avatar);
  expect(await page.locator('.pet-mini-detail').evaluate((node) => parseFloat(getComputedStyle(node).transitionDuration))).toBeLessThan(0.01);
});

for (const theme of ['light', 'dark']) {
  for (const reduced of [false, true]) {
    test(`history and cards share expansion with reachable actions (${theme}, reduced=${reduced})`, async ({ page }) => {
      await page.emulateMedia({ reducedMotion: reduced ? 'reduce' : 'no-preference' });
      await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&history=actions&queued=1');
      await page.evaluate((theme) => { document.documentElement.dataset.theme = theme; }, theme);
      const avatar = page.locator('.pet-mini-avatar-button');
      await expect(avatar).toBeVisible();
      const anchor = await avatar.boundingBox();
      await page.locator('.pet-mini-collapsed').click();
      await expect(page.locator('.pet-mini-scroll')).toBeVisible();
      await page.locator('.pet-mini-reply-toggle').click();
      await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
      await expect(page.locator('.pet-mini-scroll')).toHaveCount(0);
      await expect(page.locator('.pet-mini-detail')).toHaveClass(/is-open/);
      await page.evaluate(async () => {
        await Promise.all(document.getAnimations()
          .filter((animation) => animation.effect?.getTiming().iterations !== Infinity)
          .map((animation) => animation.finished.catch(() => {})));
      });
      const history = page.locator('.pet-mini-bubble-history');
      // Open in Avibe is pinned outside the scroll box; see the history test below.
      for (const name of ['需要授权，在 Avibe 中打开', '继续']) {
        const button = history.getByRole('button', { name, exact: true });
        await expect(button).toBeVisible();
        const bounds = await button.boundingBox(), box = await history.boundingBox();
        expect(bounds!.y).toBeGreaterThanOrEqual(box!.y);
        expect(bounds!.y + bounds!.height).toBeLessThanOrEqual(box!.y + box!.height + 1);
      }
      // Opening the history opens the input beneath it too (#3057), so the box may
      // scroll; it opens at its end, where the actions are.
      expect(await history.evaluate((node) => Math.abs(node.scrollHeight - node.clientHeight - node.scrollTop))).toBeLessThanOrEqual(1);
      expect((await page.locator('.pet-mini-collapsed').boundingBox())!.y).toBeGreaterThanOrEqual(0);
      expect(await avatar.boundingBox()).toEqual(anchor);
      // The stack expands the list and closes the history. This outside click
      // also dismisses the input, so the way back is Vibey: it opens its
      // history and input again, folding the list; then it closes
      // it, and opens it once more. Clicks are a double-click apart, which
      // would open Avibe instead.
      await page.locator('.pet-mini-collapsed').click();
      await expect(page.locator('.pet-mini-scroll')).toBeVisible();
      await expect(page.locator('.pet-mini-detail.is-open')).toHaveCount(0);
      await expect(page.getByRole('textbox')).toHaveCount(0);
      await avatar.click();
      await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
      await expect(page.locator('.pet-mini-scroll')).toHaveCount(0);
      await expect(page.locator('.pet-mini-detail')).toHaveClass(/is-open/);
      await page.waitForTimeout(DOUBLE_CLICK_GAP);
      await avatar.click();
      await expect(page.locator('.pet-mini-detail.is-open')).toHaveCount(0);
      await page.waitForTimeout(DOUBLE_CLICK_GAP);
      await avatar.click();
      await expect(page.locator('.pet-mini-detail')).toHaveClass(/is-open/);
      await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
      expect(await avatar.boundingBox()).toEqual(anchor);
      expect(await page.evaluate(() => window.petFixtureOpens)).toEqual([]);
    });
  }
}


test('an empty activity stack takes no space while history remains usable without a switcher', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&activities=0&queued=1');
  await page.locator('.pet-mini-reply-toggle').waitFor();
  const avatar = await page.locator('.pet-mini-avatar-button').boundingBox();
  // With no cards, a Vibey click opens the history straight away.
  await page.locator('.pet-mini-avatar-button').click();
  await expect(page.locator('.pet-mini-cards')).toHaveCSS('height', '0px');
  await expect(page.locator('.pet-mini-panel')).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Switch session' })).toHaveCount(0);
  await expect(page.locator('.pet-mini-session-option')).toHaveCount(0);
  await expect(page.locator('.pet-mini-detail')).toHaveClass(/is-open/);
  await expect(page.locator('.pet-mini-cards')).toHaveCSS('height', '0px');
  expect(await page.locator('.pet-mini-avatar-button').boundingBox()).toEqual(avatar);
});

test('a close during a main outage lasts until the mini document reopens', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&queued=1');
  await page.locator('.pet-mini-collapsed').click();
  const card = page.locator('.pet-mini-card[data-session-id="ses_fixture_0"]');
  await expect(card).toBeVisible();
  await page.evaluate(() => {
    window.petFixtureConnection(false);
    window.setPetMainAvailable(false);
    window.petFixtureConnection(true);
  });
  await expect(page.getByText("Couldn't open the conversation with Vibey. Try again in a moment.")).toBeVisible();
  await card.hover();
  await card.locator('.pet-mini-dismiss').click();
  await expect(card).toHaveCount(0);
  await page.evaluate(() => {
    window.petFixtureConnection(false);
    window.setPetMainAvailable(true);
    window.petFixtureConnection(true);
  });
  await expect(page.locator('.pet-mini-reply-toggle')).toBeVisible();
  await expect(card).toHaveCount(0);
  await page.reload();
  await page.locator('.pet-mini-collapsed').click();
  await expect(card).toBeVisible();
});

for (const trigger of ['reconnect', 'reactivation']) {
  test(`main resolves automatically after service recovery on ${trigger}`, async ({ page }) => {
    await page.goto('/e2e/pet-mini/fixture.html?offline=true&activities=0&queued=1');
    await expect(page.getByText("Couldn't open the conversation with Vibey. Try again in a moment.")).toBeVisible();
    await expect(page.getByRole('button', { name: 'Open in Avibe', exact: true })).toBeVisible();
    await expect(page.getByRole('textbox')).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Switch session' })).toHaveCount(0);
    if (trigger === 'reconnect') {
      await page.evaluate(() => {
        window.petFixtureConnection(false);
        window.setPetMainAvailable(true);
        window.petFixtureConnection(true);
      });
    } else {
      await page.evaluate(() => {
        Object.defineProperty(document, 'hasFocus', { configurable: true, value: () => false });
        window.dispatchEvent(new Event('blur'));
        window.setPetMainAvailable(true);
        Object.defineProperty(document, 'hasFocus', { configurable: true, value: () => true });
        window.dispatchEvent(new Event('focus'));
      });
    }
    await expect(page.locator('.pet-mini-reply-bubble')).toContainText('Ready to help');
    await page.evaluate(() => window.dispatchEvent(new CustomEvent('avibe:pet-summon', { detail: { intent: 'listen' } })));
    await page.getByRole('textbox').fill('recovered');
    await page.getByRole('textbox').press('Enter');
    await expect.poll(() => page.evaluate(() => window.petFixtureSends)).toEqual([{ sessionId: 'ses_main', payload: { text: 'recovered', metadata: { input_surface: 'mini' } } }]);
    expect(await page.evaluate(() => JSON.parse(localStorage.getItem('avibe.pet.devBinding')!).binding)).toBe('ses_main');
  });
}

for (const pose of ['idle', 'ready', 'sleeping']) {
  test(`layered art animates while visible but unfocused and pauses only when hidden (${pose})`, async ({ page }) => {
    await page.goto(`/e2e/pet-mini/fixture.html?pose=${pose}`);
    const art = page.locator('.vibey-art');
    await expect(art).toBeVisible();
    // The loops live on the layers; the root's one-shot pose-change squash is
    // allowed to finish, so it is not part of the reading.
    const playStates = () => art.evaluate((node) => [...node.querySelectorAll('*')]
      .map((element) => getComputedStyle(element))
      .filter((style) => style.animationName !== 'none')
      .map((style) => style.animationPlayState));

    // The pet window is shown without ever taking focus.
    await page.evaluate(() => {
      Object.defineProperty(document, 'hasFocus', { configurable: true, value: () => false });
      window.dispatchEvent(new Event('blur'));
    });
    await expect(art).toHaveAttribute('data-active', 'true');
    const unfocused = await playStates();
    expect(unfocused.length).toBeGreaterThan(0);
    expect(new Set(unfocused)).toEqual(new Set(['running']));

    await page.evaluate(() => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' });
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await expect(art).toHaveAttribute('data-active', 'false');
    expect(new Set(await playStates())).toEqual(new Set(['paused']));

    await page.evaluate(() => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' });
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await expect(art).toHaveAttribute('data-active', 'true');
    expect(new Set(await playStates())).toEqual(new Set(['running']));
  });
}

test('the reply bubble tail starts on the bubble border instead of poking above it', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&queued=1');
  const bubble = page.locator('.pet-mini-reply-bubble');
  await expect(bubble).toBeVisible();
  const tail = await bubble.evaluate((node) => {
    const style = getComputedStyle(node, '::after');
    return { bottom: parseFloat(style.bottom), height: parseFloat(style.height), clip: style.clipPath, transform: style.transform };
  });
  // Rotated 45deg, the square's anti-diagonal is the horizontal line through
  // its centre, where both strokes end. That centre must sit on the top edge of
  // the bubble's bottom border (the padding edge `bottom` is measured from),
  // and only the half below it may paint.
  expect(tail.transform).not.toBe('none');
  expect(tail.bottom).toBe(-tail.height / 2);
  expect(tail.clip).toBe('polygon(100% 0px, 100% 100%, 0px 100%)');
});

for (const theme of ['light', 'dark']) {
  test(`history opens upward from its toggle, with the input below (${theme})`, async ({ page }) => {
    // The history shows the latest reply alone (#3057); a long one scrolls.
    await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&history=long&reply=long&queued=1');
    await page.evaluate((theme) => { document.documentElement.dataset.theme = theme; }, theme);
    const settle = () => page.evaluate(async () => {
      await Promise.all(document.getAnimations()
        .filter((animation) => animation.effect?.getTiming().iterations !== Infinity)
        .map((animation) => animation.finished.catch(() => {})));
    });
    const toggle = page.locator('.pet-mini-reply-toggle');
    const detail = page.locator('.pet-mini-reply-bubble .pet-mini-detail');
    const history = page.locator('.pet-mini-bubble-history');
    await expect(toggle).toBeVisible();
    await settle();
    expect(await toggle.getAttribute('aria-controls')).toBe(await detail.getAttribute('id'));
    await expect(toggle.locator('svg')).toHaveClass(/lucide-chevron-up/);
    await expect(toggle.locator('svg')).toHaveCSS('transform', 'none');
    expect(await page.evaluate(() => window.petFixtureMarkReads)).toEqual([]);

    await toggle.click();
    await expect(detail).toHaveClass(/is-open/);
    await settle();
    // Opening upward: the history sits entirely above the toggle row, and the
    // input it opens with (#3057) sits below the bubble.
    const row = (await toggle.boundingBox())!;
    const box = (await history.boundingBox())!;
    expect(box.y + box.height).toBeLessThanOrEqual(row.y + 1);
    expect(box.y).toBeGreaterThanOrEqual(0);
    const bubble = (await page.locator('.pet-mini-reply-bubble').boundingBox())!;
    expect(bubble.y + bubble.height).toBeLessThanOrEqual((await page.locator('.pet-mini-input').boundingBox())!.y + 1);
    // Chat-style: it opens at the very bottom of the reply, so its start sits
    // scrolled away under the top edge fade and there is no bottom fade.
    expect(await history.evaluate((node) => Math.abs(node.scrollHeight - node.clientHeight - node.scrollTop))).toBeLessThanOrEqual(1);
    expect(await history.evaluate((node) => node.scrollTop)).toBeGreaterThan(0);
    const last = (await history.locator('.pet-mini-detail-result').last().boundingBox())!;
    expect(last.y + last.height).toBeGreaterThan(box.y);
    expect(last.y).toBeLessThan(box.y + box.height);
    expect(await history.evaluate((node) => /#000 [1-9]\d*px|rgb\(0, 0, 0\) [1-9]\d*px/.test(node.style.maskImage || node.style.webkitMaskImage))).toBe(true);
    await expect(toggle.locator('svg')).not.toHaveCSS('transform', 'none');
    await expect.poll(() => page.evaluate(() => window.petFixtureMarkReads)).toEqual(['ses_main']);

    // The history toggle is outside the input, so this click closes both.
    await toggle.click();
    await expect(page.locator('.pet-mini-detail.is-open')).toHaveCount(0);
    await expect(page.getByRole('textbox')).toHaveCount(0);
  });
}

for (const theme of ['light', 'dark']) {
  test(`Open in Avibe is an icon pinned to the open history's corner (${theme})`, async ({ page, browserName }) => {
    await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&history=long&queued=1');
    await page.evaluate((theme) => { document.documentElement.dataset.theme = theme; }, theme);
    const settle = () => page.evaluate(async () => {
      await Promise.all(document.getAnimations()
        .filter((animation) => animation.effect?.getTiming().iterations !== Infinity)
        .map((animation) => animation.finished.catch(() => {})));
    });
    const toggle = page.locator('.pet-mini-reply-toggle');
    const history = page.locator('.pet-mini-bubble-history');
    const icon = page.locator('.pet-mini-reply-bubble').getByRole('button', { name: '在 Avibe 中打开', exact: true });
    await expect(toggle).toBeVisible();
    await expect(icon).toHaveCount(0);

    await toggle.click();
    await expect(page.locator('.pet-mini-reply-bubble .pet-mini-detail')).toHaveClass(/is-open/);
    await settle();
    await expect(icon).toBeVisible();
    expect(await icon.getAttribute('title')).toBe('');
    expect((await icon.innerText()).trim()).toBe('');
    // Only the pinned icon remains: no text link inside the scrolling history.
    await expect(history.getByRole('button', { name: '在 Avibe 中打开', exact: true })).toHaveCount(0);
    expect(await history.evaluate((node) => getComputedStyle(node).scrollbarWidth)).toBe('none');

    const pinned = (await icon.boundingBox())!;
    expect(pinned.width).toBeGreaterThanOrEqual(28);
    expect(pinned.height).toBeGreaterThanOrEqual(28);
    // Inset equally from the bubble's visible edge on the top and the right.
    const bubble = page.locator('.pet-mini-reply-bubble');
    const insets = async () => {
      const [outer, button] = [(await bubble.boundingBox())!, (await icon.boundingBox())!];
      return { top: button.y - outer.y, right: outer.x + outer.width - (button.x + button.width) };
    };

    // It stays put while the history scrolls, and at the top of the scroll it
    // covers none of the content.
    for (const top of ['top', 'middle', 'bottom'] as const) {
      await history.evaluate((node, top) => {
        node.scrollTop = top === 'top' ? 0 : top === 'bottom' ? node.scrollHeight : (node.scrollHeight - node.clientHeight) / 2;
      }, top);
      await expect.poll(() => icon.boundingBox()).toEqual(pinned);
      const { top: above, right } = await insets();
      expect(Math.abs(above - right)).toBeLessThanOrEqual(0.5);
      expect(above).toBeGreaterThanOrEqual(6);
    }
    await history.evaluate((node) => { node.scrollTop = 0; });
    const first = (await history.locator('.pet-mini-detail-inner > *').first().boundingBox())!;
    expect(first.y).toBeGreaterThanOrEqual(pinned.y + pinned.height);

    // Reachable with Tab from the toggle, with a visible focus ring.
    await toggle.focus();
    // WebKit on macOS only tabs to buttons with Option held (Full Keyboard Access).
    await page.keyboard.press(browserName === 'webkit' ? 'Alt+Tab' : 'Tab');
    await expect(icon).toBeFocused();
    await expect(icon).toHaveCSS('outline-style', 'solid');

    await icon.click();
    await expect.poll(() => page.evaluate(() => window.petFixtureOpens)).toEqual([expect.stringContaining('ses_main')]);

    await toggle.click();
    await expect(icon).toHaveCount(0);
  });
}

test('the history fades over a taller, darker band than the card list', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&reply=long&activities=8&queued=1');
  const mask = (selector: string) => page.locator(selector).evaluate((node) => (node as HTMLElement).style.maskImage || (node as HTMLElement).style.webkitMaskImage);
  const scrollTo = (selector: string, where: 'top' | 'middle') => page.locator(selector).evaluate((node, where) => {
    node.scrollTop = where === 'top' ? 0 : (node.scrollHeight - node.clientHeight) / 2;
    node.dispatchEvent(new Event('scroll'));
    return node.scrollHeight - node.clientHeight;
  }, where);

  await page.locator('.pet-mini-collapsed').click();
  // Both lists open with a height transition; measure their scroll range once it has run.
  await expect.poll(() => scrollTo('.pet-mini-scroll', 'middle')).toBeGreaterThan(64);
  await expect.poll(() => mask('.pet-mini-scroll')).toContain('rgb(0, 0, 0) 32px');
  expect(await mask('.pet-mini-scroll')).toContain('calc(100% - 32px)');
  expect(await mask('.pet-mini-scroll')).not.toContain('rgba');

  await page.locator('.pet-mini-reply-toggle').click();
  await expect(page.locator('.pet-mini-reply-bubble .pet-mini-detail')).toHaveClass(/is-open/);
  await expect.poll(() => scrollTo('.pet-mini-bubble-history', 'middle')).toBeGreaterThan(96);
  // A 48px band that is already well faded across its outer two thirds. The opening
  // history settles on its latest line, so place it in the middle again until both
  // bands are drawn rather than racing that first scroll.
  await expect.poll(async () => {
    await scrollTo('.pet-mini-bubble-history', 'middle');
    return mask('.pet-mini-bubble-history');
  }).toContain('calc(100% - 48px)');
  const middle = await mask('.pet-mini-bubble-history');
  expect(middle).toContain('rgb(0, 0, 0) 48px');
  for (const stop of ['rgba(0, 0, 0, 0.12) 16.8px', 'rgba(0, 0, 0, 0.55) 33.6px', 'calc(100% - 48px)', 'rgba(0, 0, 0, 0.55) calc(100% - 33.6px)', 'rgba(0, 0, 0, 0.12) calc(100% - 16.8px)']) {
    expect(middle).toContain(stop);
  }
  // No top fade before the history is scrolled.
  await scrollTo('.pet-mini-bubble-history', 'top');
  await expect.poll(() => mask('.pet-mini-bubble-history')).toContain('rgb(0, 0, 0) 0px');
});

test('the history shows the latest reply alone, and each new reply opens at its end', async ({ page }) => {
  // Everything is read, so nothing here is about mark-read; the open-once
  // mark-read is covered above.
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&reply=long&queued=1');
  const history = page.locator('.pet-mini-bubble-history');
  const gap = () => history.evaluate((node) => node.scrollHeight - node.clientHeight - node.scrollTop);
  await page.locator('.pet-mini-reply-toggle').click();
  await expect(page.locator('.pet-mini-reply-bubble .pet-mini-detail')).toHaveClass(/is-open/);
  await expect.poll(gap).toBeLessThanOrEqual(1);

  // A new reply replaces the shown one (#3057), and is a new place to read
  // from: it opens at its end, even for a reader who had scrolled up the last.
  await history.evaluate((node) => { node.scrollTop = 0; });
  await expect.poll(() => history.evaluate((node) => node.scrollTop)).toBe(0);
  await page.evaluate(() => window.petFixtureMessage({ id: 'live_1', author: 'agent', type: 'result', text: '新的进展。'.repeat(60) }));
  await expect(history).toContainText('新的进展。');
  await expect(history).not.toContainText('这是一条很长的回复。');
  await expect.poll(gap).toBeLessThanOrEqual(1);
  expect(await page.evaluate(() => window.petFixtureMarkReads)).toEqual([]);
});

test('a latest reply taller than the history opens at its end', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&reply=long&queued=1');
  const history = page.locator('.pet-mini-bubble-history');
  await page.locator('.pet-mini-reply-toggle').click();
  await expect(page.locator('.pet-mini-reply-bubble .pet-mini-detail')).toHaveClass(/is-open/);
  expect(await history.evaluate((node) => node.scrollHeight - node.clientHeight)).toBeGreaterThan(100);
  await expect.poll(() => history.evaluate((node) => Math.abs(node.scrollHeight - node.clientHeight - node.scrollTop))).toBeLessThanOrEqual(1);
  const last = (await history.locator('.pet-mini-detail-result').last().boundingBox())!;
  const box = (await history.boundingBox())!;
  expect(last.y + last.height).toBeGreaterThan(box.y);
});

for (const theme of ['light', 'dark']) {
  test(`the open buttons show a pet tooltip on hover and keyboard focus (${theme})`, async ({ page, browserName }) => {
    await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&history=long&queued=1');
    await page.evaluate((theme) => { document.documentElement.dataset.theme = theme; }, theme);
    const tooltip = page.getByRole('tooltip');
    // Fully on screen and on top: nothing (clip, mask, scroll box) covers it.
    const unclipped = async () => {
      const box = (await tooltip.boundingBox())!;
      const viewport = page.viewportSize()!;
      expect(box.x).toBeGreaterThanOrEqual(0);
      expect(box.y).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width).toBeLessThanOrEqual(viewport.width);
      expect(box.y + box.height).toBeLessThanOrEqual(viewport.height);
      expect(await tooltip.evaluate((node) => {
        const rect = node.getBoundingClientRect();
        // The tooltip ignores the pointer; let hit testing see it for the check.
        (node as HTMLElement).style.pointerEvents = 'auto';
        const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
        (node as HTMLElement).style.pointerEvents = '';
        return hit === node;
      })).toBe(true);
      return box;
    };

    // History icon: below it, right-aligned.
    await page.locator('.pet-mini-reply-toggle').click();
    const icon = page.locator('.pet-mini-history-open');
    await expect(icon).toBeVisible();
    // No native tooltip applies: the nearest title on its ancestor chain, which
    // the browser would show, is its own empty one.
    expect(await icon.evaluate((node) => node.closest('[title]')?.getAttribute('title'))).toBe('');
    await expect(tooltip).toHaveCount(0);
    await icon.hover();
    await expect(tooltip).toHaveText('在 Avibe 中打开');
    await expect(icon).toHaveAttribute('aria-describedby', (await tooltip.getAttribute('id'))!);
    const below = await unclipped();
    const button = (await icon.boundingBox())!;
    expect(below.y).toBeGreaterThanOrEqual(button.y + button.height);
    expect(Math.abs(below.x + below.width - (button.x + button.width))).toBeLessThanOrEqual(1);
    await page.mouse.move(2, 2);
    await expect(tooltip).toHaveCount(0);
    await icon.hover();
    await expect(tooltip).toBeVisible();
    // Escape takes the tooltip first and leaves the history open.
    await page.keyboard.press('Escape');
    await expect(tooltip).toHaveCount(0);
    await expect(icon).toBeVisible();

    // Keyboard focus shows it at once, without the hover delay.
    await page.mouse.move(2, 2);
    await page.locator('.pet-mini-reply-toggle').focus();
    await page.keyboard.press(browserName === 'webkit' ? 'Alt+Tab' : 'Tab');
    await expect(icon).toBeFocused();
    await expect(tooltip).toBeVisible({ timeout: 150 });
    await page.keyboard.press('Escape');
    await expect(tooltip).toHaveCount(0);

    // Card open button: to its left, so the card scroll box cannot clip it.
    await page.locator('.pet-mini-collapsed').click();
    const cardOpen = page.locator('.pet-mini-card .pet-mini-open').first();
    await expect(cardOpen).toBeVisible();
    // The card carries its title, which a descendant inherits unless it sets
    // its own: an empty one suppresses that native tooltip.
    expect(await cardOpen.evaluate((node) => node.parentElement?.closest('[title]:not([title=""])') != null)).toBe(true);
    expect(await cardOpen.getAttribute('title')).toBe('');
    await cardOpen.hover();
    await expect(tooltip).toHaveText('在 Avibe 中打开');
    const left = await unclipped();
    const card = (await cardOpen.boundingBox())!;
    expect(left.x + left.width).toBeLessThanOrEqual(card.x);
    await page.mouse.move(2, 2);
    await expect(tooltip).toHaveCount(0);
  });
}

for (const theme of ['light', 'dark']) {
  test(`one card is always drawn in full and a Vibey click does not change it (${theme})`, async ({ page }) => {
    await page.goto('/e2e/pet-mini/fixture.html?activities=1&queued=1');
    await page.evaluate((theme) => { document.documentElement.dataset.theme = theme; }, theme);
    const settle = () => page.evaluate(async () => {
      await Promise.all(document.getAnimations()
        .filter((animation) => animation.effect?.getTiming().iterations !== Infinity)
        .map((animation) => animation.finished.catch(() => {})));
    });
    const card = page.locator('.pet-mini-card');
    const stop = card.locator('.pet-mini-stop');
    const open = card.locator('.pet-mini-open');
    const avatar = page.locator('.pet-mini-avatar-button');
    await expect(card).toHaveCount(1);
    await expect(stop).toBeVisible();
    await expect(open).toBeVisible();
    await expect(page.locator('.pet-mini-collapsed')).toHaveCount(0);
    await expect(page.locator('.pet-mini-stack-count')).toHaveCount(0);
    await expect(avatar).toHaveAttribute('aria-expanded', 'false');
    // The fixture's reply lands just after load and opens the bubble below.
    await expect(page.locator('.pet-mini-slot.is-open .pet-mini-reply-bubble')).toBeVisible();
    await settle();
    const size = async () => { const box = (await card.boundingBox())!; return { width: box.width, height: box.height }; };
    const before = await size();

    // A Vibey click opens and closes the history; the card moves with the
    // bubble beneath it but keeps its full form.
    for (const historyOpen of [true, false]) {
      await page.waitForTimeout(DOUBLE_CLICK_GAP);
      await avatar.click();
      await settle();
      expect(await size()).toEqual(before);
      await expect(stop).toBeVisible();
      await expect(open).toBeVisible();
      await expect(page.locator('.pet-mini-collapsed')).toHaveCount(0);
      await expect(avatar).toHaveAttribute('aria-expanded', String(historyOpen));
    }

    // The window passes clicks through except over hit regions, so every
    // control of the card must be one, without opening anything first.
    const inRegions = async (locator: typeof card) => {
      const target = (await locator.boundingBox())!;
      const x = target.x + target.width / 2, y = target.y + target.height / 2;
      return page.evaluate(([x, y]) => window.petLayoutHitRegions.some((rect) =>
        x >= rect.x && x < rect.x + rect.width && y >= rect.y && y < rect.y + rect.height), [x, y]);
    };
    await expect.poll(() => inRegions(stop)).toBe(true);
    await expect.poll(() => inRegions(open)).toBe(true);
    await card.hover();
    const dismiss = page.locator('.pet-mini-dismiss');
    await expect(dismiss).toBeVisible();
    await expect.poll(() => inRegions(dismiss)).toBe(true);

    // The lone card's open button is the shared one: the pet tooltip, and no
    // native tooltip inherited from the card's title.
    expect(await open.getAttribute('title')).toBe('');
    await open.hover();
    await expect(page.getByRole('tooltip')).toHaveText('Open in Avibe');
    await open.click();
    await expect.poll(() => page.evaluate(() => window.petFixtureOpens)).toEqual(['avibe://session/ses_fixture_0']);
    await stop.click();
    await expect(stop).toHaveAttribute('aria-label', 'Stop?');
    await dismiss.click();
    await expect(card).toHaveCount(0);
  });

  test(`a replied activity card folds after 30 seconds and keeps the unread badge (${theme})`, async ({ page }) => {
    await page.clock.install();
    await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&activities=3');
    await page.evaluate((theme) => { document.documentElement.dataset.theme = theme; }, theme);
    await page.locator('.pet-mini-collapsed').click();
    const replied = page.locator('.pet-mini-card[data-session-id="ses_fixture_2"]');
    await page.locator('.pet-mini-avatar-button').hover();
    await page.locator('.pet-mini-avatar-button').focus();
    await page.evaluate(() => new Promise<void>((resolve) => queueMicrotask(resolve)));
    await expect(replied).toBeVisible();
    await page.clock.runFor(29_000);
    await expect(replied).toBeVisible();
    await page.clock.runFor(1_200);
    await expect(replied).toHaveCount(0);
    await expect(page.locator('.pet-avatar > span.bg-destructive')).toBeVisible();
  });

  test(`one card stays in full beside the open history and everything fits (${theme})`, async ({ page }) => {
    await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&activities=1&history=long&queued=1');
    await page.evaluate((theme) => { document.documentElement.dataset.theme = theme; }, theme);
    const card = page.locator('.pet-mini-card');
    await expect(card.locator('.pet-mini-open')).toBeVisible();
    const anchor = await page.locator('.pet-mini-avatar-button').boundingBox();
    await page.locator('.pet-mini-reply-toggle').click();
    await expect(page.locator('.pet-mini-reply-bubble .pet-mini-detail')).toHaveClass(/is-open/);
    await page.evaluate(async () => {
      await Promise.all(document.getAnimations()
        .filter((animation) => animation.effect?.getTiming().iterations !== Infinity)
        .map((animation) => animation.finished.catch(() => {})));
    });
    await expect(card).toBeVisible();
    await expect(card.locator('.pet-mini-open')).toBeVisible();
    const cardBox = (await card.boundingBox())!;
    const bubble = (await page.locator('.pet-mini-reply-bubble').boundingBox())!;
    const avatar = (await page.locator('.pet-mini-avatar-button').boundingBox())!;
    expect(cardBox.y).toBeGreaterThanOrEqual(0);
    expect(cardBox.y + cardBox.height).toBeLessThanOrEqual(bubble.y);
    expect(avatar).toEqual(anchor);
    expect(bubble.y + bubble.height).toBeLessThanOrEqual(600);
    expect(avatar.y + avatar.height).toBeLessThanOrEqual(600);
  });
}

// Protect actual exposure and stable reply identity across refetch/reload.
test('activity exposure: covered stack cards keep their budget until expanded', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&activities=3');
  await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
  await page.locator('.pet-mini-avatar-button').hover();
  await page.clock.runFor(32_000);
  await page.locator('.pet-mini-collapsed').click();
  const replied = page.locator('.pet-mini-card[data-session-id="ses_fixture_2"]');
  await expect(replied).toBeVisible();
  await page.locator('.pet-mini-avatar-button').hover();
  await page.locator('.pet-mini-avatar-button').focus();
  await page.clock.runFor(29_000);
  await expect(replied).toBeVisible();
  await page.clock.runFor(1_500);
  await expect(replied).toHaveCount(0);
});

for (const fallback of [false, true]) {
  test(`activity identity: reload keeps expiry and a new timestamp reappears (fallback=${fallback})`, async ({ page }) => {
    await page.clock.install();
    await page.goto(`/e2e/pet-mini/fixture.html?scenario=personal&activities=3${fallback ? '&noPreviewAt' : ''}`);
    await page.locator('.pet-mini-collapsed').click();
    const replied = page.locator('.pet-mini-card[data-session-id="ses_fixture_2"]');
    await expect(replied).toBeVisible();
    await page.locator('.pet-mini-avatar-button').hover();
    await page.locator('.pet-mini-avatar-button').focus();
    await page.clock.runFor(31_000);
    await expect(replied).toHaveCount(0);
    await page.reload();
    await page.locator('.pet-mini-collapsed').click();
    await expect(page.locator('.pet-mini-panel')).toBeVisible();
    await expect(replied).toHaveCount(0);
    await expect(page.locator('.pet-avatar > span.bg-destructive')).toBeVisible();
    await page.evaluate(() => window.petFixtureReplyActivity('ses_fixture_2'));
    await expect(replied).toBeVisible();
    await page.locator('.pet-mini-avatar-button').hover();
    await page.locator('.pet-mini-avatar-button').focus();
    await page.clock.runFor(29_000);
    await expect(replied).toBeVisible();
    await page.clock.runFor(1_500);
    await expect(replied).toHaveCount(0);
  });
}

for (const operation of ['getItem', 'setItem'] as const) {
  test(`activity identity: storage ${operation} failure retains memory expiry and accepts a new reply`, async ({ page }) => {
    await page.addInitScript((operation) => {
      const read = Storage.prototype.getItem;
      const write = Storage.prototype.setItem;
      Object.defineProperty(Storage.prototype, operation, { value(this: Storage, key: string, value?: string) {
        if (key === 'avibe.pet.activityExpiry.v1') throw new Error('fixture storage unavailable');
        return operation === 'getItem' ? read.call(this, key) : write.call(this, key, value!);
      } });
    }, operation);
    const errors: string[] = [];
    page.on('pageerror', (error) => errors.push(error.message));
    await page.clock.install();
    await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&activities=3');
    await page.locator('.pet-mini-collapsed').click();
    const replied = page.locator('.pet-mini-card[data-session-id="ses_fixture_2"]');
    await expect(replied).toBeVisible();
    await page.locator('.pet-mini-avatar-button').hover();
    await page.locator('.pet-mini-avatar-button').focus();
    await page.clock.runFor(31_000);
    await expect(replied).toHaveCount(0);
    await page.evaluate(() => window.petFixtureRefreshActivity('ses_fixture_2'));
    await page.clock.runFor(1_000);
    await expect(replied).toHaveCount(0);
    await page.evaluate(() => window.petFixtureReplyActivity('ses_fixture_2'));
    await expect(replied).toBeVisible();
    expect(errors).toEqual([]);
  });
}

test('running activity cards do not spend the replied-card budget', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&activities=2');
  await page.locator('.pet-mini-collapsed').click();
  const running = page.locator('.pet-mini-card[data-session-id="ses_fixture_0"]');
  await expect(running).toBeVisible();
  await page.clock.runFor(60_000);
  await expect(running).toBeVisible();
});

test('hover pauses a replied activity card and leaves three seconds after the pointer leaves', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&activities=3');
  await page.locator('.pet-mini-collapsed').click();
  const replied = page.locator('.pet-mini-card[data-session-id="ses_fixture_2"]');
  await page.locator('.pet-mini-avatar-button').hover();
  await page.locator('.pet-mini-avatar-button').focus();
  await page.evaluate(() => new Promise<void>((resolve) => queueMicrotask(resolve)));
  await page.clock.runFor(28_000);
  await replied.hover();
  await page.clock.runFor(60_000);
  await expect(replied).toBeVisible();
  await page.locator('.pet-mini-avatar-button').hover();
  await page.locator('.pet-mini-avatar-button').focus();
  await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
  await page.evaluate(() => new Promise<void>((resolve) => queueMicrotask(resolve)));
  await page.clock.runFor(2_500);
  await expect(replied).toBeVisible();
  await page.clock.runFor(600);
  await expect(replied).toHaveCount(0);
});

test('keyboard focus pauses a replied activity card and leaves three seconds after focus moves', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&activities=3');
  await page.locator('.pet-mini-collapsed').click();
  const replied = page.locator('.pet-mini-card[data-session-id="ses_fixture_2"]');
  await page.locator('.pet-mini-avatar-button').hover();
  await page.evaluate(() => new Promise<void>((resolve) => queueMicrotask(resolve)));
  await page.clock.runFor(28_000);
  await replied.locator('.pet-mini-card-reference').focus();
  await page.clock.runFor(60_000);
  await expect(replied).toBeVisible();
  await page.locator('.pet-mini-avatar-button').focus();
  await page.evaluate(() => new Promise<void>((resolve) => queueMicrotask(resolve)));
  await page.clock.runFor(2_500);
  await expect(replied).toBeVisible();
  await page.clock.runFor(600);
  await expect(replied).toHaveCount(0);
});

test('a hidden document pauses an unread replied activity card', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&activities=3');
  await page.locator('.pet-mini-collapsed').click();
  const replied = page.locator('.pet-mini-card[data-session-id="ses_fixture_2"]');
  await page.locator('.pet-mini-avatar-button').focus();
  await page.locator('.pet-mini-avatar-button').hover();
  await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
  await page.evaluate(() => new Promise<void>((resolve) => queueMicrotask(resolve)));
  await page.clock.runFor(600);
  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await page.evaluate(() => new Promise<void>((resolve) => queueMicrotask(resolve)));
  await page.clock.runFor(60_000);
  await expect(replied).toBeVisible();
  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await page.evaluate(() => new Promise<void>((resolve) => queueMicrotask(resolve)));
  await page.clock.runFor(28_000);
  await expect(replied).toBeVisible();
  await page.clock.runFor(1_200);
  await expect(replied).toHaveCount(0);
});

test('a new activity generation gets a fresh replied-card budget, while refetch does not revive an expired one', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&activities=3');
  await page.locator('.pet-mini-collapsed').click();
  const replied = page.locator('.pet-mini-card[data-session-id="ses_fixture_2"]');
  await page.locator('.pet-mini-avatar-button').focus();
  await page.locator('.pet-mini-avatar-button').hover();
  await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
  await page.evaluate(() => new Promise<void>((resolve) => queueMicrotask(resolve)));
  await page.clock.runFor(600);
  await page.clock.runFor(30_200);
  await expect(replied).toHaveCount(0);
  await page.evaluate(() => window.petFixtureRefreshActivity('ses_fixture_2'));
  await page.clock.runFor(100);
  await expect(replied).toHaveCount(0);

  await page.evaluate(() => window.petFixtureStartActivity('ses_fixture_2'));
  await expect(replied).toBeVisible();
  await page.evaluate(() => window.petFixtureFinishActivity('ses_fixture_2'));
  await page.clock.runFor(29_000);
  await expect(replied).toBeVisible();
  await page.clock.runFor(1_200);
  await expect(replied).toHaveCount(0);
});

test('a pending activity authorization card remains visible', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&activities=3');
  await page.locator('.pet-mini-collapsed').click();
  const needsInput = page.locator('.pet-mini-card[data-session-id="ses_fixture_0"]');
  await expect(needsInput).toHaveClass(/is-needs-input/);
  await page.clock.runFor(60_000);
  await expect(needsInput).toBeVisible();
});

test('Vibey clicks with a lone card leave no hidden expansion for a second card', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?activities=1');
  const avatar = page.locator('.pet-mini-avatar-button');
  await expect(page.locator('.pet-mini-card')).toHaveCount(1);
  // Open, then close, the history: nothing is left expanded behind it.
  await avatar.click();
  await expect(avatar).toHaveAttribute('aria-expanded', 'true');
  await avatar.click();
  await expect(avatar).toHaveAttribute('aria-expanded', 'false');
  await page.evaluate(() => window.petFixtureAddActivity());
  await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
  await expect(page.locator('.pet-mini-stack-count')).toHaveText('2 items');
  await expect(page.locator('.pet-mini-scroll')).toHaveCount(0);
  await expect(avatar).toHaveAttribute('aria-expanded', 'false');
});

test('with a lone card, Vibey closes the open history and leaves the card alone', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&activities=1&queued=1');
  const card = page.locator('.pet-mini-card');
  const avatar = page.locator('.pet-mini-avatar-button');
  await expect(card.locator('.pet-mini-open')).toBeVisible();
  await page.locator('.pet-mini-reply-toggle').click();
  await expect(page.locator('.pet-mini-reply-bubble .pet-mini-detail')).toHaveClass(/is-open/);
  const size = async () => {
    await page.evaluate(async () => {
      await Promise.all(document.getAnimations()
        .filter((animation) => animation.effect?.getTiming().iterations !== Infinity)
        .map((animation) => animation.finished.catch(() => {})));
    });
    const box = (await card.boundingBox())!;
    return { width: box.width, height: box.height };
  };
  const before = await size();
  await avatar.click();
  await expect(page.locator('.pet-mini-detail.is-open')).toHaveCount(0);
  // The card moves down with the shrinking bubble, but keeps its full form.
  await expect(card.locator('.pet-mini-open')).toBeVisible();
  await expect(card.locator('.pet-mini-authorize')).toBeVisible();
  expect(await size()).toEqual(before);
  // Nothing was left expanded behind it either.
  await page.evaluate(() => window.petFixtureAddActivity());
  await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
  await expect(page.locator('.pet-mini-scroll')).toHaveCount(0);
});

test('two or more cards expand from the stack, and a Vibey click folds them as it opens its history', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?activities=2');
  const avatar = page.locator('.pet-mini-avatar-button');
  await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
  await expect(page.locator('.pet-mini-stack-count')).toBeVisible();
  // The stack is the way to expand the cards.
  await page.locator('.pet-mini-collapsed').click();
  await expect(page.locator('.pet-mini-scroll')).toBeVisible();
  await expect(page.locator('.pet-mini-card')).toHaveCount(2);
  await expect(avatar).toHaveAttribute('aria-expanded', 'false');
  // Vibey opens its history and folds the expanded list into the stack (#3057).
  await avatar.click();
  await expect(page.locator('.pet-mini-reply-bubble .pet-mini-detail')).toHaveClass(/is-open/);
  await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
  await expect(page.locator('.pet-mini-scroll')).toHaveCount(0);
  await expect(avatar).toHaveAttribute('aria-expanded', 'true');
  // Expanding the list closes the history: the two never share the space.
  await page.locator('.pet-mini-collapsed').click();
  await expect(page.locator('.pet-mini-scroll')).toBeVisible();
  await expect(page.locator('.pet-mini-detail.is-open')).toHaveCount(0);
  await expect(avatar).toHaveAttribute('aria-expanded', 'false');
});

// Vibey's bubble: shown only while the main session is active, hidden the
// moment it is not (spec §4.2).
const bubbleShown = (page: import('@playwright/test').Page) => page.locator('.pet-mini-slot.is-open .pet-mini-reply-bubble');
const bubbleSlot = (page: import('@playwright/test').Page) => page.locator('.pet-mini-slot:has(.pet-mini-reply-bubble)');
// Whether the bubble itself is reported as a region (a card moving into its old
// place is, rightly, a region of its own).
const bubbleIsRegion = (page: import('@playwright/test').Page) => page.evaluate(() => {
  const node = document.querySelector('.pet-mini-reply-bubble');
  if (!node) return false;
  const box = node.getBoundingClientRect();
  return window.petLayoutHitRegions.some((rect) => Math.abs(rect.x - box.left) <= 1 && Math.abs(rect.width - box.width) <= 1 && rect.height > 1
    && Math.abs(rect.y + rect.height - box.bottom) <= 1);
});
const settleMotion = (page: import('@playwright/test').Page) => page.evaluate(async () => {
  await Promise.all(document.getAnimations()
    .filter((animation) => animation.effect?.getTiming().iterations !== Infinity)
    .map((animation) => animation.finished.catch(() => {})));
});

test('an old, finished exchange starts with the bubble hidden, and takes no space or clicks', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh');
  await expect(page.locator('.pet-mini-avatar-button')).toBeVisible();
  await expect(page.locator('.pet-mini-reply-bubble')).toHaveCount(1);
  await expect(bubbleShown(page)).toHaveCount(0);
  await settleMotion(page);
  expect(await bubbleSlot(page).evaluate((node) => node.getBoundingClientRect().height)).toBeLessThan(1);
  await expect.poll(() => bubbleIsRegion(page)).toBe(false);
});

// The reply lingers for 30s of on-screen time after the turn ends (spec §4.2).
// It waits until the running turn and its conversation are on screen, so the
// turn's end is one this page watched happen.
const finishTurn = async (page: import('@playwright/test').Page, text = '做完了。', options: string[] = []) => {
  await expect(page.locator('.pet-mini-reply-toggle')).toContainText('思考中');
  await page.evaluate(({ text, options }) =>
    window.petFixtureFinishTurn({ id: 'live_reply', author: 'agent', type: 'result', text, content: { quick_replies: options }, read_at: null }), { text, options });
};
// Owner decision 2026-11-06: read and unread replies share the same budget.
for (const read of [false, true]) {
  test(`reply lifetime: ${read ? 'read' : 'unread'} reply stays for 30s then folds`, async ({ page }) => {
    await page.clock.install();
    await page.goto('/e2e/pet-mini/fixture.html?lang=zh&activities=0&running=1');
    await finishTurn(page);
    if (read) await page.evaluate(() => window.petFixtureRead('live_reply'));
    await page.clock.runFor(29_000);
    await expect(bubbleShown(page)).toBeVisible();
    await page.clock.runFor(1_200);
    await expect(bubbleShown(page)).toHaveCount(0);
    await expect(page.locator('.pet-mini-avatar-unread-dot')).toHaveCount(read ? 0 : 1);
    if (!read) {
      await page.evaluate(() => window.petFixtureRead('live_reply'));
      await expect(page.locator('.pet-mini-avatar-unread-dot')).toHaveCount(0);
      await expect(bubbleShown(page)).toHaveCount(0);
    }
  });
}

for (const readWhen of ['before hidden', 'while hidden', 'unread'] as const) {
  test(`reply lifetime: hidden document (${readWhen})`, async ({ page }) => {
    await page.clock.install();
    await page.goto('/e2e/pet-mini/fixture.html?lang=zh&activities=0&running=1');
    await finishTurn(page);
    if (readWhen === 'before hidden') await page.evaluate(() => window.petFixtureRead('live_reply'));
    await page.evaluate(() => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' });
      document.dispatchEvent(new Event('visibilitychange'));
    });
    if (readWhen !== 'before hidden') {
      await page.clock.runFor(60_000);
      await expect(bubbleShown(page)).toBeVisible();
      if (readWhen === 'while hidden') await page.evaluate(() => window.petFixtureRead('live_reply'));
      else await page.evaluate(() => {
        Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' });
        document.dispatchEvent(new Event('visibilitychange'));
      });
    }
    await page.clock.runFor(29_000);
    await expect(bubbleShown(page)).toBeVisible();
    await page.clock.runFor(1_200);
    await expect(bubbleShown(page)).toHaveCount(0);
    await expect(page.locator('.pet-mini-avatar-unread-dot')).toHaveCount(readWhen === 'unread' ? 1 : 0);
  });
}

test('reply lifetime: becoming read while displayed grants a full 30s without reopening expired replies', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?lang=zh&activities=0&running=1');
  await finishTurn(page);
  await page.clock.runFor(10_000);
  await page.evaluate(() => window.petFixtureRead('live_reply'));
  await page.clock.runFor(29_000);
  await expect(bubbleShown(page)).toBeVisible();
  await page.clock.runFor(1_200);
  await expect(bubbleShown(page)).toHaveCount(0);
  await expect(page.locator('.pet-mini-avatar-unread-dot')).toHaveCount(0);
});

test('reply lifetime: a pending Vault keeps the existing needs-input entry, not an expired reply', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?lang=zh&activities=0&running=1&pendingVault');
  await finishTurn(page, '还有一个待授权请求。');
  await page.evaluate(() => window.petFixtureRead('live_reply'));
  await page.clock.runFor(30_200);
  await expect(bubbleShown(page)).toHaveCount(0);
  await expect(page.locator('.pet-avatar')).toHaveAttribute('data-pose', 'needs_input');
  await page.locator('.pet-mini-avatar-button').click();
  await expect(page.locator('.pet-mini-detail.is-open').getByRole('button', { name: '需要授权，在 Avibe 中打开', exact: true })).toBeVisible();
  await page.evaluate(() => window.petFixtureResolveVault());
  await expect(page.locator('.pet-avatar')).not.toHaveAttribute('data-pose', 'needs_input');
});

test('reply lifetime: history marks a reply seen but resumes its budget after typing closes (quick suggestions)', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?lang=zh&activities=0&running=1');
  await finishTurn(page, '做完了。', ['继续', '稍后']);
  await page.locator('.pet-mini-avatar-button').click();
  await expect(page.locator('.pet-mini-detail.is-open')).toBeVisible();
  await page.clock.runFor(60_000);
  await page.locator('.pet-mini-avatar-button').click();
  await expect(page.getByRole('textbox')).toBeVisible();
  await page.getByRole('button', { name: '关闭输入', exact: true }).click();
  await page.mouse.move(2, 2);
  await expect(bubbleShown(page)).toBeVisible();
  await page.clock.runFor(29_000);
  await expect(bubbleShown(page)).toBeVisible();
  await page.clock.runFor(1_200);
  await expect(bubbleShown(page)).toHaveCount(0);
  await expect(page.locator('.pet-mini-avatar-unread-dot')).toHaveCount(0);
});

test('reply lifetime: keyboard focus pauses the budget and leaves three seconds after focus moves (quick suggestions)', async ({ page, browserName }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?lang=zh&activities=0&running=1');
  await finishTurn(page, '做完了。', ['继续', '稍后']);
  await page.clock.runFor(19_000);
  await tabToToggle(page, browserName);
  await page.clock.runFor(60_000);
  await expect(bubbleShown(page)).toBeVisible();
  await page.locator('.pet-mini-avatar-button').focus();
  await page.clock.runFor(10_000);
  await expect(bubbleShown(page)).toBeVisible();
  await page.clock.runFor(1_200);
  await expect(bubbleShown(page)).toHaveCount(0);
});

test('reply lifetime: typing near expiry pauses and resumes with at least three seconds (quick suggestions)', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?lang=zh&activities=0&running=1');
  await finishTurn(page, '做完了。', ['继续', '稍后']);
  await page.clock.runFor(29_000);
  await expect(bubbleShown(page)).toBeVisible();
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('avibe:pet-summon', { detail: { intent: 'listen' } })));
  await expect(page.getByRole('textbox')).toBeVisible();
  await page.clock.runFor(60_000);
  await page.getByRole('button', { name: '关闭输入', exact: true }).click();
  await page.mouse.move(2, 2);
  await page.clock.runFor(2_800);
  await expect(bubbleShown(page)).toBeVisible();
  await page.clock.runFor(400);
  await expect(bubbleShown(page)).toHaveCount(0);
});

// Tab (Option+Tab in WebKit, whose Tab skips buttons) until the toggle row has
// keyboard focus; with no cards it is the first stop.
const tabToToggle = async (page: import('@playwright/test').Page, browserName: string) => {
  const toggle = page.locator('.pet-mini-reply-toggle');
  for (let step = 0; step < 6 && !(await toggle.evaluate((node) => node === document.activeElement)); step += 1) {
    await page.keyboard.press(browserName === 'webkit' ? 'Alt+Tab' : 'Tab');
  }
  await expect(toggle).toBeFocused();
  expect(await toggle.evaluate((node) => node.matches(':focus-visible'))).toBe(true);
  return toggle;
};

for (const theme of ['light', 'dark']) {
  test(`a running turn shows thinking, then its reply for 30s on screen (${theme})`, async ({ page }) => {
    await page.clock.install();
    await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&running=1&asr=1');
    await page.evaluate((theme) => { document.documentElement.dataset.theme = theme; }, theme);
    await page.clock.runFor(500);
    await expect(bubbleShown(page)).toBeVisible();
    await expect(page.locator('.pet-mini-reply-toggle')).toContainText('思考中');
    await finishTurn(page);
    await page.clock.runFor(100);
    await expect(bubbleShown(page)).toBeVisible();
    await expect(page.locator('.pet-mini-reply-toggle')).toContainText('做完了。');
    await page.clock.runFor(29_500);
    await expect(bubbleShown(page)).toBeVisible();
    await page.clock.runFor(1_000);
    await expect(bubbleShown(page)).toHaveCount(0);
    await settleMotion(page);
    await page.clock.runFor(100);
    await expect.poll(() => bubbleIsRegion(page)).toBe(false);
  });
}

test('a background completion arriving during the linger does not take over its summary', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&running=1');
  await page.clock.runFor(500);
  await finishTurn(page);
  await page.clock.runFor(1_000);
  await expect(page.locator('.pet-mini-reply-toggle')).toContainText('做完了。');
  await page.evaluate(() => window.petFixtureMessage({
    id: 'background', author: 'agent', type: 'result', text: '后台任务也完成了。', read_at: null, metadata: { detached: true },
  }));
  await page.clock.runFor(500);
  await expect(page.locator('.pet-mini-reply-toggle')).toContainText('做完了。');
  await expect(page.locator('.pet-mini-reply-toggle')).not.toContainText('后台任务');
});

test('the pointer over the lingering reply holds it, and leaving leaves at least 3s (quick suggestions)', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&running=1');
  await page.clock.runFor(500);
  await finishTurn(page, '做完了。', ['继续', '稍后']);
  // Within the last second of the 30s linger.
  await page.clock.runFor(29_000);
  await page.locator('.pet-mini-reply-toggle').hover();
  await page.clock.runFor(60_000);
  await expect(bubbleShown(page)).toBeVisible();
  await page.mouse.move(2, 2);
  await page.clock.runFor(2_800);
  await expect(bubbleShown(page)).toBeVisible();
  await page.clock.runFor(400);
  await expect(bubbleShown(page)).toHaveCount(0);
});

test('keyboard focus in the lingering reply keeps it until focus moves on', async ({ page, browserName }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&running=1&activities=0');
  await page.clock.runFor(500);
  await finishTurn(page);
  await page.clock.runFor(100);
  await tabToToggle(page, browserName);
  await page.clock.runFor(30_000);
  await expect(bubbleShown(page)).toBeVisible();
  // Focus pauses the full budget. Moving on resumes its unspent time.
  await page.locator('.pet-mini-avatar-button').focus();
  await page.clock.runFor(30_200);
  await expect(bubbleShown(page)).toHaveCount(0);
});

test('a Vibey click on the lingering reply opens its history, then the input holds the slot', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&running=1');
  await page.clock.runFor(500);
  await finishTurn(page);
  await page.clock.runFor(2_000);
  const avatar = page.locator('.pet-mini-avatar-button');
  await avatar.click();
  await page.clock.runFor(600);
  await expect(page.locator('.pet-mini-reply-bubble .pet-mini-detail')).toHaveClass(/is-open/);
  await expect.poll(() => page.locator('.pet-mini-bubble-history').evaluate((node) => Math.abs(node.scrollHeight - node.clientHeight - node.scrollTop))).toBeLessThanOrEqual(1);
  await avatar.click();
  await page.clock.runFor(300);
  await expect(bubbleShown(page)).toHaveCount(0);
});

test('the lingering reply\'s toggle row opens its history; closing it hides the bubble and leaves focus in the input', async ({ page, browserName }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&running=1&activities=0');
  await page.clock.runFor(500);
  await finishTurn(page);
  await page.clock.runFor(1_000);
  // From the keyboard, so focus is inside the bubble as it goes (WebKit does
  // not focus a button on a mouse click).
  await tabToToggle(page, browserName);
  await page.keyboard.press('Enter');
  await page.clock.runFor(300);
  await expect(page.locator('.pet-mini-reply-bubble .pet-mini-detail')).toHaveClass(/is-open/);
  // The history opened with the input (#3057); closing it from the toggle
  // hides the bubble, and focus moves to the input that stays.
  await page.locator('.pet-mini-reply-toggle').focus();
  await page.keyboard.press('Enter');
  await page.clock.runFor(300);
  await expect(bubbleShown(page)).toHaveCount(0);
  await expect(page.getByRole('textbox')).toBeFocused();
});

test('a running turn keeps the bubble shown beyond the reply budget', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&running=1');
  await expect(bubbleShown(page)).toBeVisible();
  await page.clock.runFor(60_000);
  await expect(bubbleShown(page)).toBeVisible();
});

test('quick suggestions in old history do not reopen the bubble on load', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?lang=zh&activities=0&history=actions');
  await expect(page.locator('.pet-mini-detail-result')).toContainText('Ready to help');
  await expect(bubbleShown(page)).toHaveCount(0);
  await page.locator('.pet-mini-avatar-button').click();
  await expect(page.locator('.pet-mini-detail.is-open').getByRole('button', { name: '继续', exact: true })).toBeVisible();
});

for (const theme of ['light', 'dark']) {
  test(`a Vibey click opens the history from a hidden bubble, and a second hides it again (${theme})`, async ({ page }) => {
    await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&history=long&asr=1');
    await page.evaluate((theme) => { document.documentElement.dataset.theme = theme; }, theme);
    const avatar = page.locator('.pet-mini-avatar-button');
    await expect(avatar).toBeVisible();
    await expect(bubbleShown(page)).toHaveCount(0);
    await expect(avatar).toHaveAttribute('aria-label', '最近几轮');
    await expect(avatar).toHaveAttribute('aria-expanded', 'false');

    await avatar.click();
    await expect(bubbleShown(page)).toBeVisible();
    await expect(page.locator('.pet-mini-reply-bubble .pet-mini-detail')).toHaveClass(/is-open/);
    await expect(avatar).toHaveAttribute('aria-expanded', 'true');
    await expect.poll(() => page.locator('.pet-mini-bubble-history').evaluate((node) => Math.abs(node.scrollHeight - node.clientHeight - node.scrollTop))).toBeLessThanOrEqual(1);

    // Closing the history leaves nothing active, so the bubble hides at once.
    await avatar.click();
    await expect(page.locator('.pet-mini-detail.is-open')).toHaveCount(0);
    await expect(bubbleShown(page)).toHaveCount(0);
    await expect(avatar).toHaveAttribute('aria-expanded', 'false');
  });
}

test('keyboard activation of Vibey toggles the history like a click', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh');
  const avatar = page.locator('.pet-mini-avatar-button');
  await avatar.focus();
  await page.keyboard.press('Enter');
  await expect(page.locator('.pet-mini-reply-bubble .pet-mini-detail')).toHaveClass(/is-open/);
  await expect(avatar).toHaveAttribute('aria-expanded', 'true');
  // Opening it opens the input and moves focus there (#3057); back on Vibey,
  // the key closes it again.
  await expect(page.getByRole('textbox')).toBeFocused();
  await avatar.focus();
  await page.keyboard.press('Enter');
  await expect(page.locator('.pet-mini-detail.is-open')).toHaveCount(0);
  await expect(avatar).toHaveAttribute('aria-expanded', 'false');
});

test('a Vibey click with no conversation yet opens the input and no empty history', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?main=false&activities=0');
  const avatar = page.locator('.pet-mini-avatar-button');
  await expect(avatar).toBeVisible();
  await avatar.click();
  // The main card opens straight to the input (#3057); with nothing to show,
  // no history is drawn above it.
  await expect(page.getByRole('textbox')).toBeVisible();
  await expect(page.locator('.pet-mini-reply-bubble')).toHaveCount(0);
  await expect(avatar).toHaveAttribute('aria-expanded', 'false');
});

for (const target of ['history', 'window background']) {
  test(`an outside click in the ${target} dismisses the Mini input`, async ({ page }) => {
    await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&history=long&activities=0');
    await page.locator('.pet-mini-avatar-button').click();
    await expect(page.getByRole('textbox')).toBeVisible();
    if (target === 'history') await page.locator('.pet-mini-bubble-history p').first().click();
    else await page.mouse.click(2, 2);
    await expect(page.getByRole('textbox')).toHaveCount(0);
    await expect(page.locator('.pet-mini-detail.is-open')).toHaveCount(1);
    expect(await page.evaluate(() => window.petFixtureSends)).toEqual([]);
  });
}

for (const dismiss of ['outside', 'keyboard']) {
  test(`the Mini draft survives ${dismiss} dismissal and reopening`, async ({ page }) => {
    await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&history=long&activities=0');
    const avatar = page.locator('.pet-mini-avatar-button');
    const input = page.getByRole('textbox');
    await avatar.click();
    await input.fill('保留这段草稿\nand its next line');
    if (dismiss === 'outside') await page.locator('.pet-mini-bubble-history p').first().click();
    else await page.getByRole('button', { name: '关闭输入', exact: true }).click();
    await expect(input).toHaveCount(0);
    await avatar.hover();
    await page.getByRole('button', { name: '输入消息', exact: true }).click();
    await expect(input).toHaveValue('保留这段草稿\nand its next line');
    await expect(input).toBeFocused();
    // The original automatic opening path also recovers the same draft.
    await page.locator('.pet-mini-bubble-history p').first().click();
    await expect(input).toHaveCount(0);
    await page.waitForTimeout(DOUBLE_CLICK_GAP);
    await avatar.click();
    await page.waitForTimeout(DOUBLE_CLICK_GAP);
    await avatar.click();
    await expect(input).toHaveValue('保留这段草稿\nand its next line');
    expect(await page.evaluate(() => window.petFixtureSends)).toEqual([]);
  });
}

test('typing captures the window background without hover, then restores click-through', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&history=long&activities=0');
  const fullWindowRegions = () => page.evaluate(() => window.petLayoutHitRegions.filter((rect) =>
    rect.x === 0 && rect.y === 0 && rect.width === innerWidth && rect.height === innerHeight));
  const avatar = page.locator('.pet-mini-avatar-button');
  await expect(avatar).toBeVisible();
  await expect.poll(fullWindowRegions).toEqual([]);
  await avatar.click();
  await page.getByRole('textbox').fill('保留空白点击前的草稿');
  await expect.poll(fullWindowRegions).toEqual([{ x: 0, y: 0, width: 460, height: 600 }]);
  // The native shell uses the same rect.hover flag. The capture region must
  // not make blank space count as hovering Vibey or its dock.
  expect(await page.evaluate(() => window.petLayoutHitRegions.some((rect) =>
    rect.hover && rect.x <= 2 && rect.y <= 2))).toBe(false);
  expect(await page.evaluate(() => document.elementFromPoint(2, 2)?.closest('[data-pet-root]') !== null)).toBe(true);
  await page.mouse.click(2, 2);
  await expect(page.getByRole('textbox')).toHaveCount(0);
  await expect.poll(fullWindowRegions).toEqual([]);
  expect(await page.evaluate(() => window.petLayoutHitRegions.some((rect) =>
    rect.x <= 2 && rect.y <= 2 && rect.x + rect.width > 2 && rect.y + rect.height > 2))).toBe(false);
  await avatar.hover();
  await page.getByRole('button', { name: '输入消息', exact: true }).click();
  await expect(page.getByRole('textbox')).toHaveValue('保留空白点击前的草稿');
  await expect.poll(fullWindowRegions).toHaveLength(1);
  await page.getByRole('textbox').click();
  await expect.poll(fullWindowRegions).toHaveLength(1);
  await page.waitForTimeout(DOUBLE_CLICK_GAP);
  await avatar.click();
  await expect(page.getByRole('textbox')).toHaveValue('保留空白点击前的草稿');
  await page.getByRole('button', { name: '关闭输入', exact: true }).click();
  await expect.poll(fullWindowRegions).toEqual([]);
  expect(await page.evaluate(() => window.petFixtureSends)).toEqual([]);
});

test('voice capture releases the typing background and blank clicks do not cancel voice', async ({ page }) => {
  // Keep microphone acquisition pending: exercises real voice.busy without
  // accessing a physical microphone or a transcription service.
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true, value: { getUserMedia: () => new Promise(() => {}) },
    });
  });
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&history=long&activities=0&asr=1');
  await page.locator('.pet-mini-avatar-button').click();
  await page.getByRole('textbox').fill('draft before voice');
  const fullWindowRegions = () => page.evaluate(() => window.petLayoutHitRegions.filter((rect) =>
    rect.x === 0 && rect.y === 0 && rect.width === innerWidth && rect.height === innerHeight));
  await expect.poll(fullWindowRegions).toHaveLength(1);
  await page.locator('.pet-mini-dock').getByRole('button', { name: '语音输入', exact: true }).click();
  await expect(page.locator('.pet-mini-marquee')).toBeVisible();
  await expect.poll(fullWindowRegions).toEqual([]);
  await page.mouse.click(2, 2);
  await expect(page.locator('.pet-mini-marquee')).toBeVisible();
  await page.evaluate(() => window.dispatchEvent(new Event('blur')));
  await expect(page.locator('.pet-mini-marquee')).toBeVisible();
});

test('clicking and selecting in the Mini input keeps it open, while window blur dismisses it', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&history=long&activities=0');
  await page.locator('.pet-mini-avatar-button').click();
  const input = page.getByRole('textbox');
  await input.fill('keep this draft');
  await input.click();
  await expect(input).toBeFocused();
  await input.dblclick();
  expect(await input.evaluate((node: HTMLTextAreaElement) => node.selectionEnd - node.selectionStart)).toBeGreaterThan(0);
  await expect(input).toHaveValue('keep this draft');
  await page.evaluate(() => window.dispatchEvent(new Event('blur')));
  await expect(input).toHaveCount(0);
  await page.locator('.pet-mini-avatar-button').hover();
  await page.getByRole('button', { name: '输入消息', exact: true }).click();
  await expect(input).toHaveValue('keep this draft');
});

for (const opening of ['pet click', 'keyboard', 'voice shortcut']) {
  test(`a blur before the Mini window focuses does not dismiss a newly opened composer (${opening})`, async ({ page }) => {
    await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&history=long&activities=0');
    // A raw shortcut event has no locator auto-wait: send it after Mini has
    // mounted and received its initial shell layout, just like the click paths.
    await expect(page.locator('.pet-mini-avatar-button')).toBeVisible();
    await page.evaluate(() => {
      Object.defineProperty(document, 'hasFocus', { configurable: true, value: () => false });
      window.dispatchEvent(new Event('blur'));
    });
    if (opening === 'pet click') await page.locator('.pet-mini-avatar-button').click();
    else if (opening === 'keyboard') {
      await page.locator('.pet-mini-avatar-button').hover();
      // Blur suppresses the dock until the native shell reports pointer re-entry.
      await page.evaluate(() => {
        window.dispatchEvent(new CustomEvent('avibe:pet-hover', { detail: { hover: false } }));
        window.dispatchEvent(new CustomEvent('avibe:pet-hover', { detail: { hover: true } }));
      });
      await expect(page.locator('.pet-mini-dock')).toHaveCSS('opacity', '1');
      await expect(page.locator('.pet-mini-dock')).toHaveCSS('pointer-events', 'auto');
      await page.getByRole('button', { name: '输入消息', exact: true }).click();
    } else {
      await page.evaluate(() => window.dispatchEvent(new CustomEvent('avibe:pet-summon', { detail: { intent: 'listen' } })));
    }
    const input = page.getByRole('textbox');
    await expect(input).toBeVisible();
    await page.evaluate(() => window.dispatchEvent(new Event('blur')));
    await expect(input).toBeVisible();
    await page.evaluate(() => {
      Object.defineProperty(document, 'hasFocus', { configurable: true, value: () => true });
      window.dispatchEvent(new Event('focus'));
    });
    await page.evaluate(() => window.dispatchEvent(new Event('blur')));
    await expect(input).toHaveCount(0);
    // A new opening cannot inherit the previous one's acquired focus.
    await page.evaluate(() => {
      Object.defineProperty(document, 'hasFocus', { configurable: true, value: () => false });
      window.dispatchEvent(new CustomEvent('avibe:pet-summon', { detail: { intent: 'listen' } }));
    });
    await expect(input).toBeVisible();
    await page.evaluate(() => window.dispatchEvent(new Event('blur')));
    await expect(input).toBeVisible();
  });
}

test('a pre-focus blur while native expansion is pending preserves the opening composer', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?activities=0&pendingExpansion');
  await page.evaluate(() => {
    Object.defineProperty(document, 'hasFocus', { configurable: true, value: () => false });
  });
  await page.locator('.pet-mini-avatar-button').click();
  await expect(page.getByRole('textbox')).toBeVisible();
  await page.evaluate(() => {
    window.dispatchEvent(new Event('blur'));
    window.petFixtureReleaseExpansion();
  });
  await expect(page.locator('.pet-mini-detail.is-open')).toHaveCount(1);
  await expect(page.getByRole('textbox')).toBeVisible();
});

test('holding Vibey still starts input, not the history', async ({ page }) => {
  // Voice is unavailable here, so a hold opens the text input instead of
  // dictation: the same hold path, without a microphone in the test browser.
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh');
  const avatar = page.locator('.pet-mini-avatar-button');
  const box = (await avatar.boundingBox())!;
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.down();
  await page.waitForTimeout(500);
  await page.mouse.up();
  await expect(page.getByRole('textbox')).toBeVisible();
  await expect(page.locator('.pet-mini-reply-bubble .pet-mini-detail.is-open')).toHaveCount(0);
  // While typing, a Vibey click opens the history above the input and leaves
  // the input, and its draft, as they are (§5.1).
  await page.getByRole('textbox').fill('a draft');
  await avatar.click();
  await expect(page.getByRole('textbox')).toHaveValue('a draft');
  await expect(page.getByRole('textbox')).toBeFocused();
  await expect(page.locator('.pet-mini-reply-bubble .pet-mini-detail.is-open')).toHaveCount(1);
});

for (const theme of ['light', 'dark']) {
  for (const reduced of [false, true]) {
    test(`the history opens above a growing input and both fit the fixed window (${theme}, reduced=${reduced})`, async ({ page }) => {
      await page.emulateMedia({ reducedMotion: reduced ? 'reduce' : 'no-preference' });
      await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&history=long&reply=long&activities=4');
      await page.evaluate((theme) => { document.documentElement.dataset.theme = theme; }, theme);
      const avatar = page.locator('.pet-mini-avatar-button');
      await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
      const anchor = await avatar.boundingBox();
      await avatar.hover();
      await page.getByRole('button', { name: '输入消息', exact: true }).click();
      const input = page.getByRole('textbox');
      await input.fill('第一行');
      // The caret, mid-draft, survives the click: typing continues where it was.
      await input.evaluate((node: HTMLTextAreaElement) => node.setSelectionRange(2, 2));
      await avatar.click();
      await expect(page.locator('.pet-mini-detail')).toHaveClass(/is-open/);
      await expect(input).toBeFocused();
      await page.keyboard.type('·');
      await expect(input).toHaveValue('第一·行');
      await input.evaluate((node: HTMLTextAreaElement) => node.setSelectionRange(node.value.length, node.value.length));
      // Grow the draft to the input's four-line cap while the history is open.
      for (const line of ['第二行', '第三行', '第四行', '第五行']) {
        await page.keyboard.press('Shift+Enter');
        await page.keyboard.type(line);
      }
      await expect(input).toHaveValue('第一·行\n第二行\n第三行\n第四行\n第五行');
      await settleMotion(page);
      const fits = async () => {
        const stack = (await page.locator('.pet-mini-cards').boundingBox())!;
        const bubble = (await page.locator('.pet-mini-reply-bubble').boundingBox())!;
        const history = (await page.locator('.pet-mini-bubble-history').boundingBox())!;
        const form = (await page.locator('.pet-mini-input').boundingBox())!;
        expect(stack.y).toBeGreaterThanOrEqual(0);
        expect(stack.y + stack.height).toBeLessThanOrEqual(bubble.y + 1);
        expect(history.y).toBeGreaterThanOrEqual(bubble.y - 1);
        expect(history.height).toBeGreaterThan(40);
        // The tail (7px) sits in the gap above the input, which ends above Vibey.
        expect(bubble.y + bubble.height + 7).toBeLessThanOrEqual(form.y + 1);
        expect(form.y + form.height).toBeLessThanOrEqual(anchor!.y + 4 + 1);
        expect(await avatar.boundingBox()).toEqual(anchor);
        // Both are desktop input regions.
        await expect.poll(() => page.evaluate(() => {
          const covered = (selector: string) => {
            const box = document.querySelector(selector)!.getBoundingClientRect();
            return window.petLayoutHitRegions.some((rect) => rect.x <= box.left + 1 && rect.y <= box.top + 1
              && rect.x + rect.width >= box.right - 1 && rect.y + rect.height >= box.bottom - 1);
          };
          return covered('.pet-mini-reply-bubble') && covered('.pet-mini-input');
        })).toBe(true);
      };
      await fits();
      // The history scrolls inside its shrunken box, ending at the bottom.
      const history = page.locator('.pet-mini-bubble-history');
      expect(await history.evaluate((node) => node.scrollHeight > node.clientHeight)).toBe(true);
      await expect.poll(() => history.evaluate((node) => `${node.scrollTop} ${node.scrollHeight} ${node.clientHeight} ${Math.abs(node.scrollHeight - node.clientHeight - node.scrollTop) <= 1}`)).toMatch(/true$/);
      // Escape closes the history first, then the input.
      await page.keyboard.press('Escape');
      await expect(page.locator('.pet-mini-detail.is-open')).toHaveCount(0);
      await expect(input).toHaveValue('第一·行\n第二行\n第三行\n第四行\n第五行');
      await page.keyboard.press('Escape');
      await expect(page.getByRole('textbox')).toHaveCount(0);
      expect(await page.evaluate(() => window.petFixtureSends)).toEqual([]);
    });
  }
}

for (const initiallyOpen of [false, true]) {
  test(`a double-click opens the conversation in Avibe and leaves the card closed (initially open=${initiallyOpen})`, async ({ page }) => {
    await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&history=long');
    const avatar = page.locator('.pet-mini-avatar-button');
    await expect(avatar).toBeVisible();
    await page.clock.install();
    // Click times are read from performance.now(); the installed clock starts it
    // at zero, which no real click ever reads, so let some time pass first.
    await page.clock.runFor(DOUBLE_CLICK_GAP);
    if (initiallyOpen) {
      await avatar.click();
      // Past the double-click window, so the next click starts a new gesture.
      await page.clock.runFor(DOUBLE_CLICK_GAP);
      await expect(avatar).toHaveAttribute('aria-expanded', 'true');
    }
    // The first click acts at once and the second opens Avibe, closing the
    // card as it goes (#3057).
    await avatar.dblclick();
    await page.clock.runFor(600);
    await expect.poll(() => page.evaluate(() => window.petFixtureOpens)).toEqual(['avibe://session/ses_main']);
    await expect(avatar).toHaveAttribute('aria-expanded', 'false');
    await expect(page.locator('.pet-mini-detail.is-open')).toHaveCount(0);
    // The OS transfers key to the main window during pet_open.
    await page.evaluate(() => window.dispatchEvent(new Event('blur')));
    await expect(avatar).toHaveAttribute('aria-expanded', 'false');
    // A drag afterwards opens nothing more.
    const box = (await avatar.boundingBox())!;
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.down();
    await page.mouse.move(box.x + box.width / 2 + 20, box.y + box.height / 2 + 5, { steps: 4 });
    await page.mouse.up();
    await page.clock.runFor(600);
    expect(await page.evaluate(() => window.petFixtureOpens.length)).toBe(1);
  });
}

test('idle dock recovers on the first shell enter when the pointer left before blur', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?main=false&activities=0&asr=1');
  const avatar = page.locator('.pet-mini-avatar-button');
  const dock = page.locator('.pet-mini-dock');
  await avatar.hover();
  await avatar.focus();
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('avibe:pet-hover', { detail: { hover: true } })));
  await expect(dock).toHaveCSS('opacity', '1');
  await page.mouse.move(0, 0);
  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent('avibe:pet-hover', { detail: { hover: false } }));
    window.dispatchEvent(new Event('blur'));
  });
  await expect(dock).toHaveCSS('opacity', '0');
  await expect(avatar).not.toBeFocused();
  // No additional leave or window focus: the first shell enter must recover.
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('avibe:pet-hover', { detail: { hover: true } })));
  await expect(dock).toHaveCSS('opacity', '1');
  await expect(dock).toHaveCSS('pointer-events', 'auto');
});

for (const theme of ['light', 'dark']) {
  for (const cause of ['double-click', 'blur']) {
    test(`idle dock hides after ${cause} until shell leave/re-enter (${theme})`, async ({ page }, testInfo) => {
      await page.goto('/e2e/pet-mini/fixture.html?main=false&activities=0&asr=1');
      await page.evaluate((theme) => { document.documentElement.dataset.theme = theme; }, theme);
      const avatar = page.locator('.pet-mini-avatar-button');
      const dock = page.locator('.pet-mini-dock');
      await avatar.hover();
      await avatar.focus();
      await page.evaluate(() => window.dispatchEvent(new CustomEvent('avibe:pet-hover', { detail: { hover: true } })));
      await expect(dock).toHaveCSS('opacity', '1');
      if (cause === 'double-click') await avatar.dblclick();
      else await page.evaluate(() => window.dispatchEvent(new Event('blur')));
      await expect(dock).toHaveCSS('opacity', '0');
      await expect(dock).toHaveCSS('pointer-events', 'none');
      await expect(avatar).not.toBeFocused();
      await page.screenshot({ path: testInfo.outputPath('dock-suppressed.png'), animations: 'disabled' });
      // The actual pointer remains over the avatar: stale CSS hover and
      // repeated shell hover must both remain suppressed.
      await page.evaluate(() => window.dispatchEvent(new CustomEvent('avibe:pet-hover', { detail: { hover: true } })));
      await expect(dock).toHaveCSS('opacity', '0');
      await page.evaluate(() => window.dispatchEvent(new CustomEvent('avibe:pet-hover', { detail: { hover: false } })));
      await expect(dock).toHaveCSS('opacity', '0');
      await page.mouse.move(0, 0);
      await page.evaluate(() => window.dispatchEvent(new CustomEvent('avibe:pet-hover', { detail: { hover: true } })));
      await expect(dock).toHaveCSS('opacity', '1');
      await page.screenshot({ path: testInfo.outputPath('dock-reentered.png'), animations: 'disabled' });
      // Shell hover can show it again without window focus or CSS hover.
      await dock.locator('button').last().click();
      await expect(page.getByRole('textbox')).toBeVisible();
      await avatar.dblclick();
      await page.evaluate(() => window.dispatchEvent(new Event('blur')));
      // The gesture still opens Avibe; the ensuing window blur now closes
      // text composition (owner decision, 2026-11-05).
      await expect(page.getByRole('textbox')).toHaveCount(0);
      await expect(dock).not.toHaveClass(/is-active/);
    });
  }
}

for (const reduced of [false, true]) {
  test(`thinking is content-sized and centred, and the reply widens it from the centre (reduced=${reduced})`, async ({ page }) => {
    await page.emulateMedia({ reducedMotion: reduced ? 'reduce' : 'no-preference' });
    await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&running=1');
    await expect(page.locator('.pet-mini-reply-toggle')).toContainText('思考中');
    await settleMotion(page);
    const avatar = (await page.locator('.pet-mini-avatar-button').boundingBox())!;
    const centre = avatar.x + avatar.width / 2;
    const full = await page.locator('.pet-mini-slot-body').evaluate((node) => Math.min(280, node.clientWidth - 36));
    const narrow = (await page.locator('.pet-mini-reply-bubble').boundingBox())!;
    expect(narrow.width).toBeGreaterThanOrEqual(160 - 0.5);
    expect(narrow.width).toBeLessThan(full);
    expect(Math.abs(narrow.x + narrow.width / 2 - centre)).toBeLessThanOrEqual(1);
    const frames = await page.evaluate(async () => {
      const node = document.querySelector('.pet-mini-reply-bubble')!;
      window.petFixtureFinishTurn({ id: 'live_reply', author: 'agent', type: 'result', text: '做完了，细节都整理好了。', read_at: null });
      const seen: { width: number; centre: number }[] = [];
      const start = performance.now();
      while (performance.now() - start < 450) {
        await new Promise((resolve) => requestAnimationFrame(resolve));
        const box = node.getBoundingClientRect();
        seen.push({ width: box.width, centre: box.left + box.width / 2 });
      }
      return seen;
    });
    await expect(page.locator('.pet-mini-reply-toggle')).toContainText('做完了');
    for (const frame of frames) expect(Math.abs(frame.centre - centre)).toBeLessThanOrEqual(1);
    // The widening starts from the width drawn while thinking, so that width
    // leads the sequence: the first animated frame is usually sampled after
    // the morph began, and a start narrower than what was drawn (a twitch
    // inward) would otherwise go unseen. Layout snaps widths to 1/64px, so a
    // monotonic morph never steps back by more than that unit.
    const widths = [narrow.width, ...frames.map((frame) => frame.width)];
    for (let i = 1; i < widths.length; i += 1) expect(widths[i]).toBeGreaterThanOrEqual(widths[i - 1] - 1 / 64);
    expect(widths.at(-1)).toBeCloseTo(full, 0);
    const between = widths.filter((width) => width > narrow.width + 2 && width < full - 2);
    if (reduced) expect(between).toEqual([]);
    else expect(between.length).toBeGreaterThan(2);
    expect(await page.locator('.pet-mini-avatar-button').boundingBox()).toEqual(avatar);
  });
}

for (const cards of [1, 3]) {
  test(`with ${cards} card${cards > 1 ? 's' : ''}, the bubble hidden, shown or open fits without overlap`, async ({ page }) => {
    const fits = async () => {
      await settleMotion(page);
      const cardsBox = (await page.locator('.pet-mini-cards').boundingBox())!;
      const avatar = (await page.locator('.pet-mini-avatar-button').boundingBox())!;
      expect(cardsBox.y).toBeGreaterThanOrEqual(0);
      expect(avatar.y + avatar.height).toBeLessThanOrEqual(600);
      if (await bubbleShown(page).count()) {
        const bubble = (await page.locator('.pet-mini-reply-bubble').boundingBox())!;
        expect(cardsBox.y + cardsBox.height).toBeLessThanOrEqual(bubble.y + 1);
        expect(bubble.y + bubble.height).toBeLessThanOrEqual(600);
      } else {
        expect(cardsBox.y + cardsBox.height).toBeLessThanOrEqual(avatar.y + avatar.height);
      }
    };
    // Hidden, then opened by a Vibey click.
    await page.goto(`/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&activities=${cards}&history=long`);
    await expect(page.locator('.pet-mini-avatar-button')).toBeVisible();
    await expect(bubbleShown(page)).toHaveCount(0);
    await fits();
    await page.locator('.pet-mini-avatar-button').click();
    await expect(page.locator('.pet-mini-reply-bubble .pet-mini-detail')).toHaveClass(/is-open/);
    await fits();
    // Shown with its summary while Vibey works.
    await page.goto(`/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&activities=${cards}&history=long&running=1`);
    await expect(bubbleShown(page)).toBeVisible();
    await fits();
  });
}

for (const asr of [true, false]) {
  test(`the dock holds ${asr ? 'mic and keyboard' : 'the keyboard alone'} (voice ${asr ? 'available' : 'unavailable'})`, async ({ page }) => {
    await page.goto(`/e2e/pet-mini/fixture.html?scenario=personal&lang=zh${asr ? '&asr=1' : ''}`);
    await page.locator('.pet-mini-avatar-button').hover();
    const dock = page.locator('.pet-mini-dock');
    await expect(dock).toHaveCSS('opacity', '1');
    if (asr) await expect(dock.getByRole('button', { name: '语音输入', exact: true })).toBeVisible();
    const order = await dock.evaluate((node) => [...node.children].map((child) => child.tagName === 'BUTTON' ? child.getAttribute('aria-label') : child.classList.contains('pet-mini-dock-divider') ? '|' : null).filter(Boolean));
    expect(order).toEqual(asr ? ['语音输入', '|', '输入消息'] : ['输入消息']);
  });
}

// Spec §9.1: near the top of the display the shell flips the window; Vibey and
// the dock sit at its top and the column opens below them, mirrored.
for (const theme of ['light', 'dark']) {
  test(`the top layout opens the column below Vibey and the dock, mirrored (${theme})`, async ({ page }) => {
    await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&history=long&activities=3&edge=top');
    await page.evaluate((theme) => { document.documentElement.dataset.theme = theme; }, theme);
    const avatar = page.locator('.pet-mini-avatar-button');
    await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
    await settleMotion(page);
    const anchor = (await avatar.boundingBox())!;
    expect(anchor.y).toBeCloseTo(12, 0);
    expect(anchor.x + anchor.width / 2).toBeCloseTo(230, 0);
    const below = 163 - 7; // the column's top, less the bubble's tail
    const fits = async (selector: string) => {
      const box = (await page.locator(selector).first().boundingBox())!;
      expect(box.y).toBeGreaterThanOrEqual(below - 1);
      expect(box.y + box.height).toBeLessThanOrEqual(600 + 1);
      return box;
    };
    // Collapsed: the layers peek out above the front card, toward Vibey.
    const front = await fits('.pet-mini-front');
    const layer = (await page.locator('.pet-mini-layer').first().boundingBox())!;
    expect(layer.y).toBeLessThan(front.y);

    // History: the toggle row is nearest Vibey, the history opens below it,
    // the tail points up, and the stack stays below the bubble.
    await avatar.click();
    await expect(page.locator('.pet-mini-detail')).toHaveClass(/is-open/);
    await settleMotion(page);
    const toggle = await fits('.pet-mini-reply-toggle');
    const history = await fits('.pet-mini-bubble-history');
    const bubble = await fits('.pet-mini-reply-bubble');
    const stack = await fits('.pet-mini-collapsed');
    expect(toggle.y).toBeLessThan(history.y);
    expect(bubble.y + bubble.height).toBeLessThanOrEqual(stack.y + 1);
    expect(await page.locator('.pet-mini-reply-bubble').evaluate((node) => getComputedStyle(node, '::after').top)).toBe('-7px');
    const open = (await page.locator('.pet-mini-history-open').boundingBox())!;
    expect(open.y).toBeGreaterThan(history.y + history.height / 2);
    await expect.poll(() => bubbleIsRegion(page)).toBe(true);

    // The list opens below the speech slot, inside the window.
    await page.locator('.pet-mini-collapsed').click();
    await expect(page.locator('.pet-mini-scroll')).toBeVisible();
    await settleMotion(page);
    await fits('.pet-mini-scroll');

    // Input with the history: Vibey opens its history with the input (#3057),
    // folding the list; the input is nearest Vibey, the bubble below it.
    await page.waitForTimeout(DOUBLE_CLICK_GAP);
    await avatar.click();
    await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
    await expect(page.locator('.pet-mini-detail')).toHaveClass(/is-open/);
    await page.getByRole('textbox').fill('帮我看一下这周的进展');
    await settleMotion(page);
    const input = await fits('.pet-mini-input');
    const over = await fits('.pet-mini-reply-bubble');
    expect(input.y + input.height + 7).toBeLessThanOrEqual(over.y + 1);
    await fits('.pet-mini-collapsed');
    expect(await avatar.boundingBox()).toEqual(anchor);
  });
}

// Spec §9.1: while the shell drags, the window is only the strip around Vibey
// and the dock; the column has no room there and must not show as a sliver.
test('the column hides while the window is only the drag strip, and returns with the full window', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&history=long&activities=3&queued=1');
  await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
  await page.setViewportSize({ width: 460, height: 163 });
  await expect(page.locator('.pet-mini-column')).toHaveCSS('visibility', 'hidden');
  const avatar = (await page.locator('.pet-mini-avatar-button').boundingBox())!;
  expect(avatar.y).toBeCloseTo(12, 0);
  await expect.poll(() => page.evaluate(() => window.petLayoutHitRegions.every((rect) => rect.y >= 0 && rect.y + rect.height <= 163))).toBe(true);
  await page.setViewportSize({ width: 460, height: 600 });
  await expect(page.locator('.pet-mini-column')).toHaveCSS('visibility', 'visible');
});

// Spec §9.1: a layout flip moves Vibey and the column without resizing
// anything, and the desktop's input regions must follow; frequent stage
// attribute changes (busy, state) must not flood the shell with reports.
test('a layout flip re-reports the input regions, and stage attribute churn stays coalesced', async ({ page }) => {
  // No card stack and no transitions: the flip changes nothing but the
  // stage's own attribute.
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&history=long&activities=0');
  await expect(page.locator('.pet-mini-avatar-button')).toBeVisible();
  await settleMotion(page);
  await page.waitForTimeout(700);
  const vibey = () => page.evaluate(() => {
    const box = document.querySelector('.pet-mini-avatar-button')!.getBoundingClientRect();
    return window.petLayoutHitRegions.some((rect) => Math.abs(rect.y - box.top) <= 1 && Math.abs(rect.height - box.height) <= 1);
  });
  await expect.poll(vibey).toBe(true);
  await page.evaluate(() => window.petFixtureLayout(2, 'top'));
  await expect(page.locator('.pet-mini-stage')).toHaveAttribute('data-edge', 'top');
  expect((await page.locator('.pet-mini-avatar-button').boundingBox())!.y).toBeCloseTo(12, 0);
  await expect.poll(vibey).toBe(true);
  // A burst of stage attribute changes that move nothing sends no report.
  await settleMotion(page);
  await page.waitForTimeout(700);
  const before = await page.evaluate(() => window.petHitReports);
  await page.evaluate(async () => {
    const stage = document.querySelector('.pet-mini-stage')!;
    for (let frame = 0; frame < 10; frame += 1) {
      for (let i = 0; i < 20; i += 1) stage.setAttribute('data-probe', String(frame * 20 + i));
      await new Promise((resolve) => requestAnimationFrame(resolve));
    }
  });
  await page.waitForTimeout(100);
  expect(await page.evaluate(() => window.petHitReports)).toBe(before);
});

test('activity exposure: cards below the expanded scroll viewport do not spend their budget', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&activities=12');
  await page.locator('.pet-mini-collapsed').click();
  const replied = page.locator('.pet-mini-card[data-session-id="ses_fixture_2"]');
  await expect(replied).not.toBeInViewport({ ratio: 0.5 });
  await page.locator('.pet-mini-avatar-button').hover();
  await page.locator('.pet-mini-avatar-button').focus();
  await page.clock.runFor(32_000);
  await expect(replied).toHaveCount(1);
  await page.locator('.pet-mini-scroll').evaluate((node) => { node.scrollTop = node.scrollHeight; });
  await expect(replied).toBeInViewport({ ratio: 0.5 });
  await page.clock.runFor(29_000);
  await expect(replied).toHaveCount(1);
  await page.clock.runFor(1_500);
  await expect(replied).toHaveCount(0);
});

test('activity expiry storage prunes old entries and retains the newest 200', async ({ page }) => {
  await page.clock.install();
  await page.addInitScript(() => {
    const now = Date.now();
    const entries = Array.from({ length: 201 }, (_, i) => [`reply-${i}`, now - (201 - i) * 1000]);
    entries.push(['older-than-seven-days', now - 8 * 24 * 60 * 60 * 1000]);
    localStorage.setItem('avibe.pet.activityExpiry.v1', JSON.stringify(Object.fromEntries(entries)));
  });
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&activities=3');
  await page.locator('.pet-mini-collapsed').click();
  await page.locator('.pet-mini-avatar-button').hover();
  await page.locator('.pet-mini-avatar-button').focus();
  await page.clock.runFor(31_000);
  await expect(page.locator('.pet-mini-card[data-session-id="ses_fixture_2"]')).toHaveCount(0);
  const stored = await page.evaluate(() => JSON.parse(localStorage.getItem('avibe.pet.activityExpiry.v1')!));
  expect(Object.keys(stored)).toHaveLength(200);
  expect(stored['older-than-seven-days']).toBeUndefined();
  expect(stored['reply-0']).toBeUndefined();
  expect(stored['reply-200']).toEqual(expect.any(Number));
});


test('activity hover resumes when the pointer leaves the Mini window', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&activities=3');
  await page.locator('.pet-mini-collapsed').click();
  const replied = page.locator('.pet-mini-card[data-session-id="ses_fixture_2"]');
  await page.locator('.pet-mini-avatar-button').focus();
  await replied.hover();
  await page.clock.runFor(31_000);
  await expect(replied).toBeVisible();
  await page.mouse.move(-20, -20);
  await page.clock.runFor(29_000);
  await expect(replied).toBeVisible();
  await page.clock.runFor(1_500);
  await expect(replied).toHaveCount(0);
});


test('keyboard expansion releases focus when the collapsed trigger is replaced', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&activities=3');
  const stack = page.locator('.pet-mini-collapsed');
  await stack.focus();
  await stack.press('Enter');
  const replied = page.locator('.pet-mini-card[data-session-id="ses_fixture_2"]');
  await expect(replied).toBeVisible();
  await page.clock.runFor(29_000);
  await expect(replied).toBeVisible();
  await page.clock.runFor(1_500);
  await expect(replied).toHaveCount(0);
});

// Owner 2026-11-11: suggestions must not bypass expiry. Earlier lifetime
// tests used plain replies, so they could not catch the independent held flag.
for (const read of [false, true]) {
  test(`quick suggestions: ${read ? 'read' : 'unread'} expiry preserves suggestions and authorization/activity entries`, async ({ page }) => {
    await page.clock.install();
    await page.goto('/e2e/pet-mini/fixture.html?scenario=personal&lang=zh&activities=1&running=1&pendingVault');
    await finishTurn(page, '做完了。', ['继续', '稍后']);
    if (read) await page.evaluate(() => window.petFixtureRead('live_reply'));
    await page.clock.runFor(29_000);
    await expect(bubbleShown(page)).toBeVisible();
    await page.clock.runFor(1_200);
    await expect(bubbleShown(page)).toHaveCount(0);
    expect(await page.evaluate(() => window.petFixtureMarkReads)).toEqual([]);
    await expect(page.locator('.pet-mini-avatar-unread-dot')).toHaveCount(read ? 0 : 1);
    await expect(page.locator('.pet-mini-card')).toBeVisible();
    await expect(page.locator('.pet-avatar')).toHaveAttribute('data-pose', 'needs_input');
    await page.locator('.pet-mini-avatar-button').click();
    const history = page.locator('.pet-mini-detail.is-open');
    await expect(history.getByRole('button', { name: '需要授权，在 Avibe 中打开', exact: true })).toBeVisible();
    await history.getByRole('button', { name: '继续', exact: true }).click();
    await expect.poll(() => page.evaluate(() => window.petFixtureSends)).toEqual([{
      sessionId: 'ses_main', payload: { text: '继续', metadata: { quick_reply_for: 'live_reply', input_surface: 'mini' } },
    }]);
  });
}

test('quick suggestions: updating suggestions and reconnecting retain the same reply budget', async ({ page }) => {
  await page.clock.install();
  await page.goto('/e2e/pet-mini/fixture.html?lang=zh&activities=0&running=1');
  await finishTurn(page, '做完了。', ['继续']);
  await page.clock.runFor(20_000);
  await page.evaluate(() => {
    window.petFixtureUpdateMessage('live_reply', { content: { quick_replies: ['查看结果', '稍后'] } });
    window.petFixtureConnection(false);
    window.petFixtureConnection(true);
    window.petFixtureRefreshActivity('ses_main');
  });
  await page.clock.runFor(9_000);
  await expect(bubbleShown(page)).toBeVisible();
  await page.clock.runFor(1_200);
  await expect(bubbleShown(page)).toHaveCount(0);
  await page.evaluate(() => window.petFixtureUpdateMessage('live_reply', { content: { quick_replies: ['再次查看'] } }));
  await expect(bubbleShown(page)).toHaveCount(0);
  await page.locator('.pet-mini-avatar-button').click();
  await expect(page.locator('.pet-mini-detail.is-open').getByRole('button', { name: '再次查看', exact: true })).toBeVisible();
});

// Reply, activity and composer borders share one width.
// Long content and action labels must fit in both engines.
for (const width of [460, 280]) {
  for (const lang of ['en', 'zh']) {
    test(`280px reply width keeps the column and scroll/actions usable (${width}, ${lang})`, async ({ page }) => {
      await page.setViewportSize({ width, height: 600 });
      await page.goto(`/e2e/pet-mini/fixture.html?scenario=personal&activities=1&running=1&pendingVault&lang=${lang}`);
      await expect(page.locator('.pet-mini-avatar-button')).toBeVisible();
      await expect(page.locator('.pet-mini-reply-toggle')).toContainText(lang === 'zh' ? '思考中' : 'Thinking');
      await expect(page.locator('.pet-mini-card')).toBeVisible();
      await settleMotion(page);
      const avatar = await page.locator('.pet-mini-avatar-button').boundingBox();
      const card = await page.locator('.pet-mini-card').boundingBox();
      expect(card!.width).toBeCloseTo(Math.min(280, width * 0.94 - 36), 1);
      const text = '很长的中文回复。'.repeat(20) + '\n\n' + 'LongUnbrokenWord'.repeat(30) + '\n\n```text\n' + 'long_code_path_'.repeat(30) + '\n```';
      const action = lang === 'zh' ? '保留当前方案并在稍后继续查看完整结果' : 'Keep this approach and inspect the complete result later';
      await page.evaluate(({ text, action }) => window.petFixtureFinishTurn({ id: 'live_reply', author: 'agent', type: 'result', text, content: { quick_replies: [action] } }), { text, action });
      await expect(page.locator('.pet-mini-reply-toggle')).toContainText('很长');
      await settleMotion(page);
      const bubble = page.locator('.pet-mini-reply-bubble');
      const collapsed = (await bubble.boundingBox())!;
      expect(collapsed.width).toBeCloseTo(Math.min(280, width * 0.94 - 36), 1);
      expect(collapsed.height).toBeLessThanOrEqual(101);
      expect(collapsed.x).toBeCloseTo(card!.x, 1);
      expect(await page.locator('.pet-mini-avatar-button').boundingBox()).toEqual(avatar);
      expect((await page.locator('.pet-mini-card').boundingBox())!.width).toBeCloseTo(card!.width, 1);
      await page.locator('.pet-mini-reply-toggle').click();
      await expect(page.locator('.pet-mini-detail.is-open')).toBeVisible();
      await settleMotion(page);
      const input = (await page.locator('.pet-mini-input').boundingBox())!;
      const opened = (await bubble.boundingBox())!;
      expect(input.width).toBeCloseTo(opened.width, 1);
      expect(input.x).toBeCloseTo(opened.x, 1);
      const history = page.locator('.pet-mini-bubble-history');
      const metrics = await history.evaluate((node) => ({ client: node.clientWidth, scroll: node.scrollWidth, height: node.clientHeight, fullHeight: node.scrollHeight }));
      expect(metrics.scroll).toBe(metrics.client);
      expect(metrics.height).toBeLessThanOrEqual(292);
      expect(metrics.fullHeight).toBeGreaterThan(metrics.height);
      const button = history.getByRole('button', { name: action, exact: true });
      await expect(button).toBeVisible();
      const bounds = (await button.boundingBox())!, outer = (await bubble.boundingBox())!;
      expect(bounds.x).toBeGreaterThanOrEqual(outer.x);
      expect(bounds.x + bounds.width).toBeLessThanOrEqual(outer.x + outer.width);
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      await button.click();
      await expect.poll(() => page.evaluate(() => window.petFixtureSends.length)).toBe(1);
    });
  }
}

// With nothing above it the composer keeps the width it has under a reply or
// a card, so it does not jump when one appears.
for (const width of [460, 280]) {
  test(`composer keeps the card width with nothing above it (${width})`, async ({ page }) => {
    await page.setViewportSize({ width, height: 600 });
    await page.goto('/e2e/pet-mini/fixture.html?main=false&activities=0');
    await page.locator('.pet-mini-avatar-button').click();
    await expect(page.getByRole('textbox')).toBeVisible();
    await expect(page.locator('.pet-mini-reply-bubble')).toHaveCount(0);
    await settleMotion(page);
    const input = (await page.locator('.pet-mini-input').boundingBox())!;
    // WebKit lays a 94vw column out to 1/64px: within half a pixel.
    expect(input.width).toBeCloseTo(Math.min(280, width * 0.94 - 36), 0);
    expect(input.x + input.width / 2).toBeCloseTo(width / 2, 0);
  });
}

test('composer lines up with the expanded activity cards above it', async ({ page }) => {
  await page.goto('/e2e/pet-mini/fixture.html?scenario=personal');
  await page.locator('.pet-mini-collapsed').click();
  await page.locator('.pet-mini-card').first().locator('.pet-mini-card-reference').click();
  await expect(page.locator('.pet-mini-reference-chip')).toHaveCount(1);
  await settleMotion(page);
  const input = (await page.locator('.pet-mini-input').boundingBox())!;
  const card = (await page.locator('.pet-mini-card').first().boundingBox())!;
  expect(input.width).toBeCloseTo(card.width, 1);
  expect(input.x).toBeCloseTo(card.x, 1);
});

// Near a display's side the shell moves the column inward (column_offset);
// Vibey stays put and the bubble's tail still points at it.
const tailCentre = (page: import('@playwright/test').Page) => page.locator('.pet-mini-reply-bubble').evaluate((bubble) => {
  const rect = bubble.getBoundingClientRect();
  const after = getComputedStyle(bubble, '::after');
  return rect.left + bubble.clientLeft + parseFloat(after.left) + parseFloat(after.width) / 2;
});
for (const offset of [89, -89]) {
  test(`a column moved by ${offset}px keeps cards, reply and input aligned and the tail on Vibey`, async ({ page }) => {
    // The shell's window is 500px wide (desktop/runtime-host pet.rs WINDOW_WIDTH).
    await page.setViewportSize({ width: 500, height: 600 });
    await page.goto(`/e2e/pet-mini/fixture.html?scenario=personal&activities=1&running=1&offset=${offset}`);
    const avatar = page.locator('.pet-mini-avatar-button');
    await expect(avatar).toBeVisible();
    await expect(page.locator('.pet-mini-reply-toggle')).toContainText('Thinking');
    await settleMotion(page);
    const vibey = (await avatar.boundingBox())!;
    const centre = vibey.x + vibey.width / 2;
    expect(centre).toBeCloseTo(250, 0);
    const column = (await page.locator('.pet-mini-column').boundingBox())!;
    expect(column.x + column.width / 2).toBeCloseTo(250 + offset, 0);
    // The moved column stays inside the window: nothing it draws is cut.
    expect(column.x).toBeGreaterThanOrEqual(0);
    expect(column.x + column.width).toBeLessThanOrEqual(500);
    // The compact status bubble moves back toward Vibey within the column.
    const compact = (await page.locator('.pet-mini-reply-bubble').boundingBox())!;
    expect(compact.x).toBeGreaterThanOrEqual(column.x + 18 - 0.5);
    expect(compact.x + compact.width).toBeLessThanOrEqual(column.x + column.width - 18 + 0.5);
    expect(Math.abs(await tailCentre(page) - centre)).toBeLessThanOrEqual(1.5);
    // A full reply takes the column's width; the card and input line up with it.
    await page.evaluate(() => window.petFixtureFinishTurn({ id: 'edge_reply', author: 'agent', type: 'result', text: 'Done, all set.' }));
    await expect(page.locator('.pet-mini-reply-toggle')).toContainText('Done');
    await settleMotion(page);
    const bubble = (await page.locator('.pet-mini-reply-bubble').boundingBox())!;
    const card = (await page.locator('.pet-mini-card').boundingBox())!;
    expect(bubble.x).toBeCloseTo(column.x + 18, 0);
    expect(bubble.width).toBeCloseTo(280, 0);
    expect(card.x).toBeCloseTo(bubble.x, 0);
    expect(card.width).toBeCloseTo(bubble.width, 0);
    expect(Math.abs(await tailCentre(page) - centre)).toBeLessThanOrEqual(1.5);
    await page.locator('.pet-mini-reply-toggle').click();
    await expect(page.locator('.pet-mini-detail.is-open')).toBeVisible();
    await settleMotion(page);
    const input = (await page.locator('.pet-mini-input').boundingBox())!;
    expect(input.x).toBeCloseTo(bubble.x, 0);
    expect(input.width).toBeCloseTo(bubble.width, 0);
    // Vibey never moved.
    expect((await avatar.boundingBox())!).toEqual(vibey);
  });
}

for (const lang of ['en', 'zh']) {
  test(`280px activity stack aligns with reply and keeps controls (${lang})`, async ({ page }) => {
    await page.goto(`/e2e/pet-mini/fixture.html?scenario=personal&activities=3&queued=1&lang=${lang}`);
    await expect(page.locator('.pet-mini-collapsed')).toBeVisible();
    // The bubble's slot opens a frame after the stack; settle its entrance too.
    await expect(bubbleShown(page)).toBeVisible();
    await settleMotion(page);
    const bubble = (await page.locator('.pet-mini-reply-bubble').boundingBox())!;
    const front = (await page.locator('.pet-mini-card').boundingBox())!;
    expect(front.width).toBeCloseTo(280, 1);
    expect(front.x).toBeCloseTo(bubble.x, 1);
    await page.locator('.pet-mini-collapsed').click();
    await expect(page.locator('.pet-mini-card')).toHaveCount(3);
    await settleMotion(page);
    for (const card of await page.locator('.pet-mini-card').all()) {
      const bounds = (await card.boundingBox())!;
      expect(bounds.width).toBeCloseTo(280, 1);
      expect(bounds.x).toBeCloseTo(bubble.x, 1);
      const close = (await card.locator('.pet-mini-dismiss').boundingBox())!;
      expect(close.x).toBeGreaterThanOrEqual(0);
      expect(close.x + close.width).toBeLessThanOrEqual(460);
      for (const control of await card.locator('button:not(.pet-mini-dismiss)').all()) {
        const rect = (await control.boundingBox())!;
        expect(rect.x).toBeGreaterThanOrEqual(bounds.x);
        expect(rect.x + rect.width).toBeLessThanOrEqual(bounds.x + bounds.width);
      }
    }
    await page.locator('.pet-mini-authorize').click();
    await expect.poll(() => page.evaluate(() => window.petFixtureOpens.some((link) => link.includes('vr_fixture')))).toBe(true);
    await page.locator('.pet-mini-card').last().hover();
    await page.locator('.pet-mini-card').last().locator('.pet-mini-dismiss').click();
    await expect(page.locator('.pet-mini-card')).toHaveCount(2);
  });
}
