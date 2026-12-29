import { expect, test, type Page } from '@playwright/test';
import { copy } from '../support/copy';

// What a browser has to answer that jsdom cannot: the Range a real double-click,
// triple-click, or drag makes — word boundaries, a triple-click ending at the
// start of the next block, a drag resolved by hit-testing — and what the toolbar
// copies from it. The clipboard is a page-local recorder, so nothing reaches the
// machine's real clipboard.
const FIRST_BUBBLE = [
  'Before **bold words** after.',
  '',
  'Second paragraph with `code`.',
  '',
  '- first item',
  '- second item',
].join('\n');

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    const written: string[] = [];
    Object.assign(window, { __written: written });
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: async (text: string) => { written.push(text); } },
    });
  });
  await page.goto('/e2e/chat-selection/fixture.html');
});

// A point inside the transcript text where the caret lands just before
// `needle[at]` (or just after the needle when `at` is its length): a quarter
// into the character it precedes, or three quarters into the one it follows.
async function caret(page: Page, needle: string, at: number): Promise<{ x: number; y: number }> {
  return page.evaluate(([needle, at]) => {
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const start = node.textContent!.indexOf(needle);
      if (start < 0) continue;
      const char = document.createRange();
      const index = start + Math.min(at, needle.length - 1);
      char.setStart(node, index);
      char.setEnd(node, index + 1);
      const rect = char.getBoundingClientRect();
      const fraction = at < needle.length ? 0.25 : 0.75;
      return { x: rect.left + rect.width * fraction, y: rect.top + rect.height / 2 };
    }
    throw new Error(`no text node holds ${needle}`);
  }, [needle, at] as const);
}

async function copied(page: Page): Promise<string> {
  await page.getByRole('button', { name: copy('chat.selection.copy'), exact: true }).click();
  await expect.poll(() => page.evaluate(() => (window as unknown as { __written: string[] }).__written.length)).toBe(1);
  return page.evaluate(() => (window as unknown as { __written: string[] }).__written[0]);
}

async function drag(page: Page, from: { x: number; y: number }, to: { x: number; y: number }) {
  await page.mouse.move(from.x, from.y);
  await page.mouse.down();
  await page.mouse.move(to.x, to.y, { steps: 8 });
  await page.mouse.up();
}

test('a double-clicked word inside an emphasis copies as the word alone', async ({ page }) => {
  const { x, y } = await caret(page, 'words', 2);
  await page.mouse.dblclick(x, y);
  expect(await copied(page)).toBe('words');
});

test('a double-clicked code span copies as its Markdown', async ({ page }) => {
  const { x, y } = await caret(page, 'code', 2);
  await page.mouse.dblclick(x, y);
  expect(await copied(page)).toBe('`code`');
});

test('a triple-clicked paragraph copies that paragraph and nothing after it', async ({ page }) => {
  const { x, y } = await caret(page, 'Second paragraph', 3);
  await page.mouse.click(x, y, { clickCount: 3 });
  expect(await copied(page)).toBe('Second paragraph with `code`.');
});

test('a triple-clicked list item copies that item and not the next one', async ({ page }) => {
  const { x, y } = await caret(page, 'first item', 3);
  await page.mouse.click(x, y, { clickCount: 3 });
  expect(await copied(page)).toBe('- first item');
});

test('a drag from inside an emphasis copies only the characters it crosses', async ({ page }) => {
  await drag(page, await caret(page, 'bold', 1), await caret(page, 'after', 3));
  expect(await copied(page)).toBe('old words aft');
});

test('a drag across bubbles copies each selected fragment and skips the timestamp', async ({ page }) => {
  await drag(page, await caret(page, 'second item', 7), await caret(page, '加粗文字', 4));
  expect(await copied(page)).toBe('item\n\n前面 **加粗文字**');
});

test('Select all copies the bubble byte for byte', async ({ page }) => {
  const { x, y } = await caret(page, 'words', 2);
  await page.mouse.dblclick(x, y);
  await page.getByRole('button', { name: copy('chat.selection.selectAll'), exact: true }).click();
  expect(await copied(page)).toBe(FIRST_BUBBLE);
});

type ParsedRgba = { r: number; g: number; b: number; a: number };

function parseCssColor(value: string): ParsedRgba {
  const rgbaMatch = value.match(/rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)(?:[\s,/]+([\d.]+))?\s*\)/i);
  if (rgbaMatch) {
    return {
      r: Math.round(Number(rgbaMatch[1])),
      g: Math.round(Number(rgbaMatch[2])),
      b: Math.round(Number(rgbaMatch[3])),
      a: rgbaMatch[4] === undefined ? 1 : Number(rgbaMatch[4]),
    };
  }
  const srgbMatch = value.match(/color\(\s*srgb\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)(?:\s*\/\s*([\d.]+))?\s*\)/i);
  if (srgbMatch) {
    return {
      r: Math.round(Number(srgbMatch[1]) * 255),
      g: Math.round(Number(srgbMatch[2]) * 255),
      b: Math.round(Number(srgbMatch[3]) * 255),
      a: srgbMatch[4] === undefined ? 1 : Number(srgbMatch[4]),
    };
  }
  throw new Error(`Unexpected CSS color format: ${value}`);
}

test('selection wash follows the page theme even when OS color scheme differs', async ({ page }) => {
  // Reproduce iPhone dark appearance + Avibe light page: must use light --mint (#10b981), never dark #5bffa0.
  await page.emulateMedia({ colorScheme: 'dark' });
  await page.evaluate(() => {
    document.documentElement.setAttribute('data-theme', 'light');
  });

  const lightStyles = await page.evaluate(() => {
    const paragraph = document.querySelector('p')!;
    const code = document.querySelector('[data-testid="selection-code"] code')!;
    const input = document.querySelector('[data-testid="selection-input"]')!;
    const pdfSpan = document.querySelector('[data-testid="selection-pdf-span"]')!;
    return {
      paragraphSelBg: getComputedStyle(paragraph, '::selection').backgroundColor,
      paragraphSelColor: getComputedStyle(paragraph, '::selection').color,
      paragraphColor: getComputedStyle(paragraph).color,
      codeSelBg: getComputedStyle(code, '::selection').backgroundColor,
      codeSelColor: getComputedStyle(code, '::selection').color,
      codeColor: getComputedStyle(code).color,
      inputSelBg: getComputedStyle(input, '::selection').backgroundColor,
      inputSelColor: getComputedStyle(input, '::selection').color,
      inputColor: getComputedStyle(input).color,
      pdfSelBg: getComputedStyle(pdfSpan, '::selection').backgroundColor,
      pdfSelColor: getComputedStyle(pdfSpan, '::selection').color,
    };
  });

  const lightWash = parseCssColor(lightStyles.paragraphSelBg);
  expect(lightWash.r).toBeGreaterThanOrEqual(14);
  expect(lightWash.r).toBeLessThanOrEqual(18);
  expect(lightWash.g).toBeGreaterThanOrEqual(183);
  expect(lightWash.g).toBeLessThanOrEqual(187);
  expect(lightWash.b).toBeGreaterThanOrEqual(127);
  expect(lightWash.b).toBeLessThanOrEqual(131);
  expect(lightWash.a).toBeCloseTo(0.24, 1);

  // Code blocks and inputs keep their readable foreground ink when selected.
  expect(parseCssColor(lightStyles.codeSelBg).a).toBeCloseTo(0.24, 1);
  expect(lightStyles.codeSelColor).toBe(lightStyles.codeColor);
  expect(parseCssColor(lightStyles.codeSelColor).a).toBe(1);
  expect(parseCssColor(lightStyles.inputSelBg).a).toBeCloseTo(0.24, 1);
  expect(lightStyles.inputSelColor).toBe(lightStyles.inputColor);
  expect(parseCssColor(lightStyles.inputSelColor).a).toBe(1);

  // PDF text layer keeps its own ::selection override (`color: transparent`, 35% wash).
  const pdfSelColor = parseCssColor(lightStyles.pdfSelColor);
  expect(pdfSelColor.a).toBe(0);
  const pdfSelBg = parseCssColor(lightStyles.pdfSelBg);
  expect(pdfSelBg.a).toBeCloseTo(0.35, 1);

  // Reverse mismatch: light OS + dark page must use dark --mint (#5bffa0).
  await page.emulateMedia({ colorScheme: 'light' });
  await page.evaluate(() => {
    document.documentElement.setAttribute('data-theme', 'dark');
  });

  const darkStyles = await page.evaluate(() => {
    const paragraph = document.querySelector('p')!;
    return {
      paragraphSelBg: getComputedStyle(paragraph, '::selection').backgroundColor,
    };
  });

  const darkWash = parseCssColor(darkStyles.paragraphSelBg);
  expect(darkWash.r).toBeGreaterThanOrEqual(89);
  expect(darkWash.r).toBeLessThanOrEqual(93);
  expect(darkWash.g).toBeGreaterThanOrEqual(253);
  expect(darkWash.g).toBeLessThanOrEqual(255);
  expect(darkWash.b).toBeGreaterThanOrEqual(158);
  expect(darkWash.b).toBeLessThanOrEqual(162);
  expect(darkWash.a).toBeCloseTo(0.24, 1);
});

// Owner, 2026-12-29: the toolbar comes when the mouse button is let go, never while it is down.
test('the toolbar waits for the release through every pause, and a new drag hides it at once', async ({ page }) => {
  const toolbar = page.getByRole('toolbar');
  const from = await caret(page, 'Before', 0);
  const middle = await caret(page, 'after', 2);
  const to = await caret(page, 'paragraph', 5);
  // Every moment it stood on the page while the words were being dragged over.
  await page.evaluate(() => {
    const seen = { down: false, whileDown: 0 };
    Object.assign(window, { __seen: seen });
    addEventListener('pointermove', (event) => { seen.down = event.buttons === 1; }, true);
    addEventListener('pointerup', () => { seen.down = false; }, true);
    const look = () => {
      if (seen.down && document.querySelector('[role="toolbar"]') && !getSelection()?.isCollapsed) seen.whileDown += 1;
      requestAnimationFrame(look);
    };
    look();
  });
  const whileDown = () => page.evaluate(() => (window as unknown as { __seen: { whileDown: number } }).__seen.whileDown);

  await page.mouse.move(from.x, from.y);
  await page.mouse.down();
  await page.mouse.move(middle.x, middle.y, { steps: 6 });
  await page.waitForTimeout(900);
  await page.mouse.move(to.x, to.y, { steps: 6 });
  await page.waitForTimeout(900);
  await expect(toolbar).toHaveCount(0);
  await page.mouse.up();
  await expect(toolbar).toBeVisible();

  // From words outside the selection: on it, the browser would drag the words themselves.
  const other = await caret(page, '前面', 0);
  await page.mouse.move(other.x, other.y);
  await page.mouse.down();
  await page.mouse.move(other.x + 60, other.y, { steps: 6 });
  await expect(toolbar).toHaveCount(0);
  await page.waitForTimeout(600);
  await expect(toolbar).toHaveCount(0);
  await page.mouse.up();
  await expect(toolbar).toBeVisible();
  // At most the frame in which the old selection goes.
  expect(await whileDown()).toBeLessThanOrEqual(2);
});

test('a release outside the page still brings the toolbar', async ({ page }) => {
  const from = await caret(page, 'Before', 0);
  const to = await caret(page, 'paragraph', 5);
  await page.mouse.move(from.x, from.y);
  await page.mouse.down();
  await page.mouse.move(to.x, to.y, { steps: 6 });
  await page.mouse.move(-20, to.y, { steps: 3 });
  await page.mouse.up();
  await page.mouse.move(to.x, to.y + 200);
  await expect(page.getByRole('toolbar')).toBeVisible();
});
