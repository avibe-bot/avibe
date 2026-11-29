import { expect, test } from '../support/browserTest';

const TURN = 'turn_0123456789abcdef0123456789abcdef';

for (const lang of ['en', 'zh'] as const) {
  test.describe(lang, () => {
    test.beforeEach(async ({ page }) => {
      await page.addInitScript((value) => localStorage.setItem('i18nextLng', value), lang);
      await page.route('**/*', async (route) => {
        const url = new URL(route.request().url());
        if (url.origin !== 'http://127.0.0.1:5227' || route.request().method() !== 'GET') return route.abort();
        if (url.pathname === `/api/models/turns/${TURN}/provenance`) {
          return route.fulfill({ json: { provenance: {
            contract_version: 23, turn_id: TURN, agent: 'codex', requested_model_id: 'fixture-model',
            outcome: 'failed_terminal', failed_attempts: [], blockers: [],
            terminal_error: { source_id: 'fixture-source', configured_model_id: 'fixture-model', reason: 'engine_down' },
          } } });
        }
        if (url.pathname === '/api/models/sources') return route.fulfill({ json: { sources: [] } });
        if (url.pathname.startsWith('/api/')) return route.abort();
        return route.continue();
      });
    });

    test('copy record is below the turn ID and inside the notice at narrow widths', async ({ page }) => {
      for (const width of [320, 390, 768]) {
        await page.setViewportSize({ width, height: 844 });
        await page.goto('/e2e/chat-interactions/fixture.html?failure');
        await page.getByRole('button', { name: lang === 'zh' ? '查看详情' : 'Show details' }).click();
        const copy = page.getByRole('button', { name: lang === 'zh' ? '复制记录' : 'Copy record' });
        const button = (await copy.boundingBox())!;
        const turn = (await page.getByText(TURN, { exact: true }).boundingBox())!;
        const bubble = (await page.locator('[data-message-id="notice"] .group\\/message > div').first().boundingBox())!;
        expect(button.y).toBeGreaterThanOrEqual(turn.y + turn.height);
        expect(button.x).toBeGreaterThanOrEqual(bubble.x);
        expect(button.x + button.width).toBeLessThanOrEqual(bubble.x + bubble.width);
        expect(button.y + button.height).toBeLessThanOrEqual(bubble.y + bubble.height);
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
      }
    });

    test('Harness rows and groups stay inside their row at phone widths', async ({ page }) => {
      for (const width of [320, 390]) {
        await page.setViewportSize({ width, height: 844 });
        await page.goto('/e2e/chat-interactions/fixture.html?harness');
        const rows = page.locator('[data-message-id], [data-harness-group]');
        await expect(rows).toHaveCount(5);
        for (const row of await rows.all()) {
          // Every drawn box against the row's column (its first child, the
          // bubble-width cap): a chip sized to its text spills past the column
          // while the column keeps its width.
          const spill = await row.evaluate((node) => {
            const column = node.firstElementChild!;
            const edge = column.getBoundingClientRect().right;
            return Math.max(...[...column.querySelectorAll('*')].map((child) => child.getBoundingClientRect().right - edge));
          });
          expect(spill).toBeLessThanOrEqual(0.5);
        }
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
      }
    });

    test('inline Session, Bot, and Agent chips stay vertically centred without changing paragraph line height', async ({ page }) => {
      for (const { width, fontSize } of [
        { width: 768, fontSize: 12 },
        { width: 768, fontSize: 14 },
        { width: 768, fontSize: 20 },
        { width: 390, fontSize: 14 },
      ]) {
        await page.setViewportSize({ width, height: 844 });
        await page.goto(`/e2e/chat-interactions/fixture.html?mentions&fontSize=${fontSize}`);
        const md = page.locator('[data-message-id="mentions"] .vr-markdown');
        await expect(md.locator('.vr-mention-chip')).toHaveCount(8);

        const metrics = await md.evaluate((root) => {
          const paragraphs = [...root.querySelectorAll('p')];
          const plainParagraph = paragraphs[0];
          const chippedParagraph = paragraphs[1];
          const collectLineMetrics = (el: Element) => {
            const textTops: number[] = [];
            const lineBands: number[] = [];
            const addBand = (midY: number) => {
              if (!lineBands.some((y) => Math.abs(y - midY) < 6)) lineBands.push(midY);
            };
            const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
            let node: Text | null;
            while ((node = walker.nextNode() as Text | null)) {
              if (!node.textContent?.trim() || node.parentElement?.closest('.vr-mention-chip')) continue;
              const range = document.createRange();
              range.selectNodeContents(node);
              for (const tr of range.getClientRects()) {
                if (tr.width < 1 || tr.height < 1) continue;
                if (!textTops.some((y) => Math.abs(y - tr.top) < 4)) textTops.push(tr.top);
                addBand((tr.top + tr.bottom) / 2);
              }
            }
            for (const chip of el.querySelectorAll('.vr-mention-chip')) {
              const r = chip.getBoundingClientRect();
              if (r.height > 0) addBand((r.top + r.bottom) / 2);
            }
            textTops.sort((a, b) => a - b);
            lineBands.sort((a, b) => a - b);
            // Adjacent text-line steps are only single-line steps when no solo-chip
            // line sits between two text lines.
            const steps = textTops.length === lineBands.length
              ? textTops.slice(1).map((y, idx) => y - textTops[idx])
              : [];
            return { lineCount: Math.max(1, lineBands.length), steps };
          };
          const chipRows = [...root.querySelectorAll('.vr-mention-chip')].map((chip) => {
            const r = chip.getBoundingClientRect();
            const midY = (r.top + r.bottom) / 2;
            const block = chip.closest('p, li, h1, h2, h3, h4, h5, h6')!;
            // Find a non-chip text character sitting on the same visual line as this chip.
            let lineTextMidY: number | null = null;
            const walker = document.createTreeWalker(block, NodeFilter.SHOW_TEXT);
            let node: Text | null;
            while ((node = walker.nextNode() as Text | null)) {
              if (!node.textContent?.trim() || node.parentElement?.closest('.vr-mention-chip')) continue;
              const range = document.createRange();
              range.selectNodeContents(node);
              for (const tr of range.getClientRects()) {
                if (tr.width < 1 || tr.height < 1) continue;
                const tMid = (tr.top + tr.bottom) / 2;
                if (Math.abs(tMid - midY) < 12) {
                  lineTextMidY = tMid;
                  break;
                }
              }
              if (lineTextMidY !== null) break;
            }
            return {
              text: chip.textContent,
              height: r.height,
              deltaMidY: lineTextMidY === null ? null : midY - lineTextMidY,
            };
          });
          const plain = collectLineMetrics(plainParagraph);
          const chipped = collectLineMetrics(chippedParagraph);
          return {
            plainHeight: plainParagraph.getBoundingClientRect().height,
            plainLineCount: plain.lineCount,
            plainSteps: plain.steps,
            chippedHeight: chippedParagraph.getBoundingClientRect().height,
            chippedLineCount: chipped.lineCount,
            chippedSteps: chipped.steps,
            chipRows,
          };
        });

        // Compare the chipped paragraph against the identical plain-text control
        // paragraph (same CJK/Latin script mix and fallback fonts) rather than the
        // primary font's CSS line-height strut, so the test isolates chip impact.
        const plainPerLine = metrics.plainHeight / metrics.plainLineCount;
        const chippedPerLine = metrics.chippedHeight / metrics.chippedLineCount;
        expect(Math.abs(chippedPerLine - plainPerLine)).toBeLessThanOrEqual(0.75);
        const baselineStep = metrics.plainSteps[0] ?? plainPerLine;
        for (const step of metrics.chippedSteps) {
          expect(Math.abs(step - baselineStep)).toBeLessThanOrEqual(0.75);
        }
        // On narrow 390px screens a long list-item chip can wrap onto its own line without
        // sibling text; every chip that shares a line with prose must sit optically centred.
        const inlineRows = metrics.chipRows.filter((row) => row.deltaMidY !== null);
        expect(inlineRows.length).toBeGreaterThanOrEqual(width >= 768 ? 8 : 5);
        for (const row of inlineRows) {
          expect(Math.abs(row.deltaMidY!)).toBeLessThanOrEqual(1.6);
        }
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
      }
    });

    test('select all survives the complete native tap and can still be dismissed', async ({ page }, testInfo) => {
      await page.goto('/e2e/chat-interactions/fixture.html');
      await page.locator('strong').evaluate((node) => {
        const range = document.createRange();
        range.selectNodeContents(node);
        const selection = window.getSelection()!;
        selection.removeAllRanges();
        selection.addRange(range);
      });
      const selectAll = page.getByRole('button', { name: lang === 'zh' ? '全选' : 'Select all' });
      await expect(selectAll).toBeVisible();
      // Real React/DOM delivery is needed here: a passive touchend listener
      // would appear correct in jsdom but fail to cancel the browser default.
      await page.evaluate(() => document.addEventListener('touchend', (event) => {
        document.body.dataset.touchEndConsumed = String(event.defaultPrevented);
      }, { once: true }));
      if (testInfo.project.use.hasTouch) {
        await selectAll.tap();
        await expect(page.locator('body')).toHaveAttribute('data-touch-end-consumed', 'true');
      } else await selectAll.click();
      // Inspect after the compatibility mouse/click events and the selection
      // debounce, not just synchronously inside the pointerup handler.
      await page.waitForTimeout(900);
      expect(await page.evaluate(() => window.getSelection()?.toString())).toContain('Second paragraph 🌱.');
      await expect(page.getByRole('toolbar')).toBeVisible();
      // Headless touch browsers do not expose the OS selection menu/handles;
      // clear through the Selection API to check that no sticky lock restores it.
      await page.evaluate(() => window.getSelection()?.removeAllRanges());
      await expect(page.getByRole('toolbar')).toBeHidden();
    });
  });
}
