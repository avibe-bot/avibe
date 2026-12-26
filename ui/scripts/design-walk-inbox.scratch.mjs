// SCRATCH (the Inbox to hold in the hand), never merged: walks the prototype as a hand would, inside the
// design-shot run (its browser, its dev server), and writes a picture after each step and what the page
// counted into <out>/_walk.
import { mkdir, writeFile } from 'node:fs/promises';
import { join } from 'node:path';

export async function inboxWalk({ context, base, out }) {
  const dir = join(out, '_walk');
  await mkdir(dir, { recursive: true });
  const result = { pages: [] };
  const open = async (frame, { theme = 'light', lang = 'zh', width = 390, height = 844, v } = {}) => {
    const page = await context.newPage();
    await page.setViewportSize({ width, height });
    const errors = [];
    page.on('console', (message) => message.type() === 'error' && errors.push(message.text().slice(0, 300)));
    page.on('pageerror', (error) => errors.push(`pageerror: ${String(error).slice(0, 300)}`));
    await page.goto(`${base}design.html?frame=${encodeURIComponent(`inbox/rows/${frame}`)}&theme=${theme}&lang=${lang}${v ? `&v=${v}` : ''}`);
    await page.waitForSelector('body[data-design-ready]', { timeout: 15_000 }).catch(() => errors.push('never ready'));
    await page.waitForTimeout(800);
    return { page, errors };
  };
  // What the room counted, and what a box cut (a summary shown in part).
  const counted = (page) => page.evaluate(() => {
    const room = document.querySelector('[data-inbox-lab]');
    const entries = [...document.querySelectorAll('[data-inbox-entry], article[data-inbox-session-id]')];
    return {
      way: room?.getAttribute('data-inbox-lab'),
      entries: Number(room?.getAttribute('data-inbox-entries')),
      characters: Number(room?.getAttribute('data-inbox-characters')),
      controls: Number(room?.getAttribute('data-inbox-controls-count')),
      lines: Number(room?.getAttribute('data-inbox-lines')),
      shown: entries.length,
      heights: [...new Set(entries.map((each) => Math.round(each.getBoundingClientRect().height)))],
      cut: [...document.querySelectorAll('[data-inbox-said]')].filter((each) => each.scrollHeight > each.clientHeight + 1 || each.scrollWidth > each.clientWidth + 1).map((each) => each.textContent?.slice(0, 24)),
      strip: document.querySelector('[data-inbox-count]')?.textContent ?? null,
    };
  });
  const TOAST = '.fixed.z-\\[100\\]';

  // The page to hold: the three ways, then 2 as a hand would use it.
  for (const [theme, lang] of [['light', 'zh'], ['dark', 'zh'], ['light', 'en']]) {
    const tag = theme === 'dark' ? '-dark' : lang === 'en' ? '-en' : '';
    const { page, errors } = await open('try', { theme, lang });
    const step = { frame: `try${tag}`, errors, counts: [] };
    const act = async (name, run) => {
      try {
        await run();
      } catch (error) {
        errors.push(`${name}: ${String(error).split('\n')[0].slice(0, 160)}`);
      }
    };
    for (const each of ['today', 'one', 'two']) {
      await act(`pick ${each}`, async () => {
        await page.click(`[data-inbox-pick="${each}"]`);
        await page.waitForTimeout(900);
        step.counts.push(await counted(page));
        await page.screenshot({ path: join(dir, `try-${each}${tag}.png`) });
      });
    }
    if (!tag) {
      await act('two all', async () => {
        await page.click('[data-inbox-filter="all"]');
        await page.waitForTimeout(700);
        step.all = await counted(page);
        await page.screenshot({ path: join(dir, 'try-two-all.png') });
      });
      await act('two open', async () => {
        await page.click('[data-inbox-entry="ses_in_refunds"]');
        await page.waitForTimeout(700);
        await page.click('[data-inbox-back]');
        await page.waitForTimeout(900);
        step.back = await counted(page);
      });
      await act('two bell', async () => {
        await page.click('[data-inbox-bell]');
        await page.waitForTimeout(600);
        step.switches = await page.evaluate(() => [...document.querySelectorAll('[role="switch"]')].map((each) => `${each.getAttribute('aria-label')}:${each.getAttribute('aria-checked')}`));
        await page.screenshot({ path: join(dir, 'try-two-bell.png') });
        // 会话消息 off: the bell says so, the ordinary conversations' counts turn grey.
        await page.click('[role="switch"] >> nth=2');
        await page.waitForTimeout(500);
        await page.keyboard.press('Escape');
        await page.waitForTimeout(700);
        step.bell = await page.evaluate(() => ({ mode: document.querySelector('[data-inbox-bell]')?.getAttribute('data-inbox-bell'), word: document.querySelector('[data-inbox-bell-word]')?.textContent ?? null }));
        await page.screenshot({ path: join(dir, 'try-two-muted.png') });
      });
      await act('two mark all', async () => {
        await page.click('[data-inbox-filter="unread"]');
        await page.waitForTimeout(500);
        await page.click('[data-inbox-markall]');
        await page.waitForTimeout(1000);
        step.marked = await page.evaluate((toast) => ({
          empty: document.querySelector('[data-inbox-empty]')?.textContent ?? null,
          button: Boolean(document.querySelector('[data-inbox-markall]')),
          toast: [...document.querySelectorAll(`${toast} span, ${toast} button`)].map((each) => each.textContent).filter(Boolean).join(' | '),
        }), TOAST);
        await page.screenshot({ path: join(dir, 'try-two-marked.png') });
        await page.click(`${TOAST} button >> nth=0`);
        await page.waitForTimeout(1000);
        step.undone = await counted(page);
        step.undoneButton = await page.evaluate(() => Boolean(document.querySelector('[data-inbox-markall]')));
        await page.screenshot({ path: join(dir, 'try-two-undone.png') });
      });
    }
    result.pages.push(step);
    await page.close();
  }

  // 2's row over the list at its worst, on narrow phones, in both languages.
  for (const [width, lang] of [[375, 'zh'], [390, 'zh'], [375, 'en'], [390, 'en'], [430, 'en']]) {
    const { page, errors } = await open('two-many', { width, lang });
    const facts = await page.evaluate(() => {
      const row = document.querySelector('[data-inbox-row]');
      if (!row) return null;
      const box = row.getBoundingClientRect();
      const kids = [...row.querySelectorAll('[data-inbox-control]')].map((each) => {
        const at = each.getBoundingClientRect();
        return `${(each.textContent ?? '').trim().slice(0, 16) || 'bell'} ${Math.round(at.left)}-${Math.round(at.right)}`;
      });
      return { row: `${Math.round(box.left)}-${Math.round(box.right)}`, kids, overflow: row.scrollWidth > row.clientWidth + 1, word: document.querySelector('[data-inbox-bell-word]')?.textContent ?? null };
    }).catch((error) => String(error).slice(0, 200));
    result.pages.push({ frame: `two-many-${width}-${lang}`, errors, facts });
    await page.screenshot({ path: join(dir, `narrow-${width}-${lang}.png`), clip: { x: 0, y: 0, width, height: 330 } });
    await page.close();
  }
  await writeFile(join(dir, 'facts.json'), JSON.stringify(result, null, 1));
}
