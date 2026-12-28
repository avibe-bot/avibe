import { expect, test, type Page } from '../support/browserTest';

// Deterministic animation-clock checks for revise-latest live swap motion (Commit A),
// working indicator leaving alone (Commit B), and quick-reply touch press-target guard (Commit C).
// Every motion assertion steps Web Animation `currentTime` explicitly instead of sleeping.

async function stubClipboard(page: Page) {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: async () => undefined, readText: async () => '' },
    });
    document.execCommand = () => false;
  });
}

async function openFixture(page: Page, query: string) {
  await stubClipboard(page);
  await page.route('**/api/**', (route) =>
    route.fulfill({ status: 503, json: { error: 'No backend in this fixture' } }),
  );
  await page.goto(`/e2e/chat-scroll/fixture.html?images=0&count=30&lang=zh&${query}`);
  await expect(page.getByTestId('chat-transcript').locator('[data-message-id]').first()).toBeVisible();
  await expect(page.locator('[contenteditable="true"]').first()).toBeAttached();
  await expect
    .poll(() =>
      page
        .getByTestId('chat-transcript')
        .evaluate((el) => Math.round(el.scrollHeight - el.clientHeight - el.scrollTop)),
    )
    .toBeLessThan(1);
  // Wait for any finite initial open animations to settle cleanly (skip infinite dots spinners).
  await page.evaluate(() =>
    Promise.all(
      document
        .getAnimations()
        .filter((a) => a.effect?.getComputedTiming().iterations !== Infinity)
        .map((a) => a.finished.catch(() => {})),
    ),
  );
}

/**
 * Run a DOM-mutating callback inside the page, immediately capture and pause every newly created
 * Web Animation on the transcript so callers can scrub `currentTime` deterministically.
 */
async function triggerAndFreezeAnimations<TArg, TRes>(
  page: Page,
  fn: (arg: TArg) => TRes,
  arg: TArg,
): Promise<{ result: TRes; count: number }> {
  return page.evaluate(
    async ({ fnSource, fnArg }) => {
      const existing = new Set(document.getAnimations());
      const runner = new Function('arg', `return (${fnSource})(arg);`) as (a: unknown) => unknown;
      const result = runner(fnArg) as TRes;
      const collect = () =>
        document
          .getAnimations()
          .filter((a) => !existing.has(a) && a.effect?.getComputedTiming().iterations !== Infinity);
      let created = collect();
      for (let i = 0; i < 15 && created.length === 0; i += 1) {
        await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
        created = collect();
      }
      for (const anim of created) {
        anim.pause();
        anim.currentTime = 0;
      }
      (window as unknown as { __frozenAnims?: Animation[] }).__frozenAnims = created;
      return { result, count: created.length };
    },
    { fnSource: fn.toString(), fnArg: arg },
  );
}

async function seekFrozenAnimations(page: Page, timeMs: number) {
  await page.evaluate((t) => {
    const list = (window as unknown as { __frozenAnims?: Animation[] }).__frozenAnims ?? [];
    for (const anim of list) {
      if (anim.playState !== 'idle') anim.currentTime = t;
    }
  }, timeMs);
}

test.describe('revise-latest motion, working dots, and quick-reply touch guard', () => {
  test('A: live rewrite swap order, unchanged start/end DOM stability, clip-path growth, wash, composer stability, and button hold', async ({
    page,
  }) => {
    await openFixture(page, 'reviseLatest=1');

    // Push rev 1 with unchanged start, replaceable middle, unchanged end, and quick replies.
    const msgId = await page.evaluate(() => {
      const row = window.__scrollLab.arrive({
        author: 'agent',
        type: 'result',
        source: 'agent',
        text: '开头段保持不变，用来检查节点不被重新挂载。\n\n旧中间段：周二下午三点同步进度。\n\n结尾段同样不变，滑移过程中不得跳动。',
        revision: 1,
        content: { quick_replies: ['用浅色', '用深色'] },
      });
      return row.id;
    });
    await page.evaluate(() => Promise.all(document.getAnimations().map((a) => a.finished.catch(() => {}))));

    // Type a draft into the composer and keep focus there to verify A.11 (composer never moves, keeps draft & focus).
    const editor = page.locator('[contenteditable="true"]').first();
    await editor.click();
    await page.keyboard.type('我的草稿');
    const beforeState = await page.evaluate((id) => {
      const row = document.querySelector<HTMLElement>(`[data-message-id="${id}"]`)!;
      const md = row.querySelector<HTMLElement>('.vr-markdown')!;
      const startP = md.children[0] as HTMLElement;
      const endP = md.children[2] as HTMLElement;
      (window as unknown as { __revStartNode?: Element; __revEndNode?: Element }).__revStartNode = startP;
      (window as unknown as { __revStartNode?: Element; __revEndNode?: Element }).__revEndNode = endP;
      const composer = document.querySelector<HTMLElement>('[contenteditable="true"]')!;
      const qr = row.querySelector<HTMLElement>('[data-quick-replies]')!;
      return {
        startTop: startP.getBoundingClientRect().top,
        endTop: endP.getBoundingClientRect().top,
        composerTop: composer.getBoundingClientRect().top,
        qrHeight: qr.getBoundingClientRect().height,
      };
    }, msgId);

    // Trigger live rewrite (middle expands from 1 paragraph to 2; same quick-reply words) and freeze all new animations at t=0.
    const frozen = await triggerAndFreezeAnimations(
      page,
      (id: string) => {
        window.__scrollLab.updateRow(id, {
          text: '开头段保持不变，用来检查节点不被重新挂载。\n\n新中间段一：上线时间已调整到周三上午十点，所有联调项已完成。\n\n新中间段二：复验清单已更新，请确认帮助文档默认主题。\n\n结尾段同样不变，滑移过程中不得跳动。',
          revision: 2,
          revised_at: new Date().toISOString(),
          content: { quick_replies: ['用浅色', '用深色'] },
        });
        return true;
      },
      msgId,
    );
    expect(frozen.count).toBeGreaterThan(0);

    const sampleAt = async (t: number) => {
      await seekFrozenAnimations(page, t);
      return page.evaluate((id) => {
        const row = document.querySelector<HTMLElement>(`[data-message-id="${id}"]`)!;
        const bubble = row.querySelector<HTMLElement>('[data-message-bubble]')!;
        const md = bubble.querySelector<HTMLElement>('.vr-markdown')!;
        const ghost = document.querySelector<HTMLElement>(`[data-rewrite-ghost="${id}"]`);
        const qr = row.querySelector<HTMLElement>('[data-quick-replies]')!;
        const washes = Array.from(md.querySelectorAll<HTMLElement>('[data-rewrite-wash]'));
        const composer = document.querySelector<HTMLElement>('[contenteditable="true"]')!;
        const win = window as unknown as { __revStartNode?: Element; __revEndNode?: Element };
        const visibleBottomOf = (node: HTMLElement): { bottom: number; visible: boolean } => {
          const r = node.getBoundingClientRect();
          const cp = getComputedStyle(node).clipPath;
          const m = /^inset\(([^)]+)\)/.exec(cp);
          if (!m) return { bottom: r.bottom, visible: r.height > 0.5 };
          const parts = m[1].trim().split(/\s+/).map((v) => parseFloat(v));
          const bottomInset =
            parts.length === 1 ? parts[0] : parts.length === 2 ? parts[0] : parts[2];
          if (!Number.isFinite(bottomInset)) return { bottom: r.bottom, visible: r.height > 0.5 };
          const visBottom = r.bottom - bottomInset;
          return { bottom: visBottom, visible: visBottom > r.top + 0.5 };
        };
        const new1Box = visibleBottomOf(md.children[1] as HTMLElement);
        const new2Box = visibleBottomOf(md.children[2] as HTMLElement);
        const shellBox = document.querySelector<HTMLElement>(
          `[data-rewrite-shell="${id}"] [data-rewrite-shell-box]`,
        );
        const activeLowerBorderEl = shellBox ?? bubble;
        const lowerStyle = activeLowerBorderEl ? getComputedStyle(activeLowerBorderEl) : null;
        return {
          childCount: md.children.length,
          sameStartNode: md.children[0] === win.__revStartNode,
          sameEndNode: md.children[3] === win.__revEndNode,
          startOpacity: parseFloat(getComputedStyle(md.children[0]).opacity),
          new1Opacity: parseFloat(getComputedStyle(md.children[1]).opacity),
          new2Opacity: parseFloat(getComputedStyle(md.children[2]).opacity),
          endOpacity: parseFloat(getComputedStyle(md.children[3]).opacity),
          new1VisBottom: new1Box.bottom,
          new1Visible: new1Box.visible,
          new2VisBottom: new2Box.bottom,
          new2Visible: new2Box.visible,
          endTop: md.children[3].getBoundingClientRect().top,
          ghostPresent: ghost !== null,
          ghostAriaHidden: ghost?.getAttribute('aria-hidden') ?? null,
          ghostInert: ghost?.inert ?? false,
          ghostOpacity: ghost ? parseFloat(getComputedStyle(ghost).opacity) : 0,
          lowerBorderWidth: lowerStyle ? parseFloat(lowerStyle.borderBottomWidth) : 0,
          lowerBorderColor: lowerStyle ? lowerStyle.borderBottomColor : '',
          lowerBorderRadius: lowerStyle ? parseFloat(lowerStyle.borderBottomLeftRadius) : 0,
          washCount: washes.length,
          washOpacities: washes.map((w) => parseFloat(getComputedStyle(w).opacity)),
          startHasWash: md.children[0].querySelector('[data-rewrite-wash]') !== null,
          endHasWash: md.children[3].querySelector('[data-rewrite-wash]') !== null,
          qrHeld: qr.hasAttribute('data-quick-replies-held'),
          qrHeight: qr.getBoundingClientRect().height,
          composerTop: composer.getBoundingClientRect().top,
          composerText: composer.textContent ?? '',
          composerFocused: document.activeElement === composer || composer.contains(document.activeElement),
        };
      }, msgId);
    };

    // t = 0 ms: ghost full, new words hidden (never overlapping), unchanged start/end kept & at pre-swap position,
    // whole old bubble lower border + rounded corners visible, buttons held with place kept.
    const s0 = await sampleAt(0);
    expect(s0.childCount).toBe(4);
    expect(s0.sameStartNode).toBe(true);
    expect(s0.sameEndNode).toBe(true);
    expect(s0.startOpacity).toBe(1);
    expect(s0.endOpacity).toBe(1);
    expect(s0.ghostPresent).toBe(true);
    expect(s0.ghostAriaHidden).toBe('true');
    expect(s0.ghostInert).toBe(true);
    expect(s0.ghostOpacity).toBeGreaterThan(0.95);
    expect(s0.new1Opacity).toBe(0);
    expect(s0.new2Opacity).toBe(0);
    expect(s0.lowerBorderWidth).toBeGreaterThanOrEqual(1);
    expect(s0.lowerBorderColor).not.toBe('rgba(0, 0, 0, 0)');
    expect(s0.lowerBorderRadius).toBeGreaterThanOrEqual(12);
    expect(s0.washCount).toBe(2);
    expect(s0.startHasWash).toBe(false);
    expect(s0.endHasWash).toBe(false);
    expect(s0.qrHeld).toBe(true);
    expect(Math.abs(s0.qrHeight - beforeState.qrHeight)).toBeLessThan(2);
    expect(Math.abs(s0.endTop - beforeState.endTop)).toBeLessThan(3);
    expect(Math.abs(s0.composerTop - beforeState.composerTop)).toBeLessThan(1);
    expect(s0.composerText).toContain('我的草稿');
    expect(s0.composerFocused).toBe(true);

    // t = 45 ms: old ghost is fading out; new words are STILL 0; old lower border still whole.
    const s45 = await sampleAt(45);
    expect(s45.ghostOpacity).toBeGreaterThan(0.1);
    expect(s45.ghostOpacity).toBeLessThan(0.99);
    expect(s45.new1Opacity).toBe(0);
    expect(s45.new2Opacity).toBe(0);
    expect(s45.lowerBorderWidth).toBeGreaterThanOrEqual(1);

    // Check MUST 4 (no text overlap when opacity > 0.1) & MUST 5 (lower border + rounded corners intact) across 95..350 ms.
    for (const t of [95, 140, 180, 220, 350]) {
      const st = await sampleAt(t);
      if (st.new1Opacity > 0.1 && st.new1Visible) expect(st.new1VisBottom).toBeLessThanOrEqual(st.endTop + 0.5);
      if (st.new2Opacity > 0.1 && st.new2Visible) expect(st.new2VisBottom).toBeLessThanOrEqual(st.endTop + 0.5);
      expect(st.lowerBorderWidth).toBeGreaterThanOrEqual(1);
      expect(st.lowerBorderColor).not.toBe('rgba(0, 0, 0, 0)');
      expect(st.lowerBorderRadius).toBeGreaterThanOrEqual(12);
    }

    // t = 180 ms: ghost is gone (0), new words are fading in, pale mint wash is visible.
    const s180 = await sampleAt(180);
    expect(s180.ghostOpacity).toBe(0);
    expect(s180.new1Opacity).toBeGreaterThan(0.2);
    expect(s180.new1Opacity).toBeLessThan(1);
    expect(s180.washOpacities[0]).toBeGreaterThan(0.7);

    // t = 350 ms: new words at full opacity, wash still softly visible.
    const s350 = await sampleAt(350);
    expect(s350.new1Opacity).toBe(1);
    expect(s350.new2Opacity).toBe(1);
    expect(s350.washOpacities[0]).toBeGreaterThan(0.5);
    expect(s350.washOpacities[0]).toBeLessThan(0.99);

    // t = 3200 ms: 3 s pale mint wash has faded completely to 0.
    const s3200 = await sampleAt(3200);
    expect(s3200.washOpacities[0]).toBe(0);
  });

  test('A: live rewrite shrink and widen hold whole old outline for first ~90 ms (no L-shape, no word outside bubble); scrolled up moves nothing', async ({
    page,
  }) => {
    await openFixture(page, 'reviseLatest=1');

    const msgId = await page.evaluate(() => {
      const row = window.__scrollLab.arrive({
        author: 'agent',
        type: 'result',
        source: 'agent',
        text: '开头段保持不变。\n\n较长的旧第二段：这里原本写了两三行详细说明，等下改写后会大幅缩减为一小句。\n\n旧第三段：这一整段在改写后也会被删除。',
        revision: 1,
        content: { quick_replies: ['选项一', '选项二', '选项三'] },
      });
      return row.id;
    });
    await page.evaluate(() =>
      Promise.all(
        document
          .getAnimations()
          .filter((a) => a.effect?.getComputedTiming().iterations !== Infinity)
          .map((a) => a.finished.catch(() => {})),
      ),
    );

    const beforeBubbleRect = await page
      .locator(`[data-message-id="${msgId}"] [data-message-bubble]`)
      .evaluate((el) => {
        const r = el.getBoundingClientRect();
        return { width: r.width, height: r.height, right: r.right };
      });

    // Shrink bubble (shorter AND narrower!) & reduce buttons from 3 -> 1.
    const frozen = await triggerAndFreezeAnimations(
      page,
      (id: string) => {
        window.__scrollLab.updateRow(id, {
          text: '开头段保持不变。\n\n精简后。',
          revision: 2,
          revised_at: new Date().toISOString(),
          content: { quick_replies: ['仅剩一项'] },
        });
      },
      msgId,
    );
    expect(frozen.count).toBeGreaterThan(0);

    await seekFrozenAnimations(page, 45);
    const shrink45 = await page.evaluate((id) => {
      const row = document.querySelector<HTMLElement>(`[data-message-id="${id}"]`)!;
      const bubble = row.querySelector<HTMLElement>('[data-message-bubble]')!;
      const md = bubble.querySelector<HTMLElement>('.vr-markdown')!;
      const ghost = document.querySelector<HTMLElement>(`[data-rewrite-ghost="${id}"]`);
      const shellBox = document.querySelector<HTMLElement>(
        `[data-rewrite-shell="${id}"] [data-rewrite-shell-box]`,
      );
      const ghostWordMaxRight = ghost
        ? Math.max(
            0,
            ...Array.from(ghost.querySelectorAll<HTMLElement>('.vr-markdown > *')).map(
              (el) => el.getBoundingClientRect().right,
            ),
          )
        : 0;
      return {
        afterWidth: bubble.getBoundingClientRect().width,
        afterHeight: bubble.getBoundingClientRect().height,
        afterRight: bubble.getBoundingClientRect().right,
        nativeBorderColor: getComputedStyle(bubble).borderColor,
        shellOpacity: shellBox ? parseFloat(getComputedStyle(shellBox).opacity) : 0,
        shellRight: shellBox ? shellBox.getBoundingClientRect().right : 0,
        shellWidth: shellBox ? shellBox.getBoundingClientRect().width : 0,
        ghostWordMaxRight,
        startOpacity: parseFloat(getComputedStyle(md.children[0]).opacity),
        newOpacity: parseFloat(getComputedStyle(md.children[1]).opacity),
        ghostOpacity: ghost ? parseFloat(getComputedStyle(ghost).opacity) : 0,
        qrHeld: row.querySelector('[data-quick-replies]')!.hasAttribute('data-quick-replies-held'),
        btnCount: row.querySelectorAll('[data-quick-replies] button').length,
      };
    }, msgId);
    expect(shrink45.afterHeight).toBeLessThan(beforeBubbleRect.height - 10);
    expect(shrink45.afterWidth).toBeLessThan(beforeBubbleRect.width - 10);
    // First ~90 ms holds WHOLE old outline, native border transparent (no L-shape), no word sticks outside!
    expect(shrink45.nativeBorderColor).toBe('rgba(0, 0, 0, 0)');
    expect(shrink45.shellOpacity).toBeGreaterThan(0.95);
    expect(Math.abs(shrink45.shellWidth - beforeBubbleRect.width)).toBeLessThan(1.5);
    expect(shrink45.ghostWordMaxRight).toBeLessThanOrEqual(shrink45.shellRight + 1);
    expect(shrink45.startOpacity).toBe(1);
    expect(shrink45.newOpacity).toBe(0);
    expect(shrink45.ghostOpacity).toBeGreaterThan(0.1);
    expect(shrink45.qrHeld).toBe(true);
    expect(shrink45.btnCount).toBe(1);

    // Narrower: at three fixed times (150, 220, 310 ms) the right edge travels smoothly strictly between
    // oldRight and newRight, and no visible word stands outside the travelling outline!
    let prevNarrowRight = beforeBubbleRect.right;
    for (const t of [150, 220, 310]) {
      await seekFrozenAnimations(page, t);
      const st = await page.evaluate((id) => {
        const row = document.querySelector<HTMLElement>(`[data-message-id="${id}"]`)!;
        const md = row.querySelector<HTMLElement>('.vr-markdown')!;
        const shellBox = document.querySelector<HTMLElement>(
          `[data-rewrite-shell="${id}"] [data-rewrite-shell-box]`,
        )!;
        const maxVisRight = Math.max(
          0,
          ...Array.from(md.children)
            .filter((el): el is HTMLElement => el instanceof HTMLElement && parseFloat(getComputedStyle(el).opacity) > 0.1)
            .map((el) => {
              const range = document.createRange();
              range.selectNodeContents(el);
              return range.getBoundingClientRect().right;
            }),
        );
        return { shellRight: shellBox.getBoundingClientRect().right, maxVisRight };
      }, msgId);
      expect(st.shellRight).toBeLessThan(prevNarrowRight - 0.5);
      expect(st.shellRight).toBeGreaterThan(shrink45.afterRight + 0.5);
      expect(st.maxVisRight).toBeLessThanOrEqual(st.shellRight + 1);
      prevNarrowRight = st.shellRight;
    }

    // Resume animations and let them finish.
    await page.evaluate(() => {
      for (const anim of (window as unknown as { __frozenAnims?: Animation[] }).__frozenAnims ?? []) {
        anim.play();
      }
    });
    await expect(page.locator(`[data-message-id="${msgId}"] [data-quick-replies-held]`)).toHaveCount(0, {
      timeout: 2000,
    });

    const narrowRestRect = await page
      .locator(`[data-message-id="${msgId}"] [data-message-bubble]`)
      .evaluate((el) => {
        const r = el.getBoundingClientRect();
        return { width: r.width, right: r.right };
      });

    // Also test WIDENING (narrow -> wide): at t = 45 ms old narrow outline stays whole; at three fixed
    // times (150, 240, 340 ms) the right edge travels smoothly between oldRight and newRight, and new
    // words are clipped at the travelling right edge so no word sticks outside!
    await triggerAndFreezeAnimations(
      page,
      (id: string) => {
        window.__scrollLab.updateRow(id, {
          text: '开头段保持不变。\n\n变宽后的长句子：这一段比之前宽很多，确认右边缘平滑展开且新字绝不伸出气泡轮廓外。',
          revision: 3,
          revised_at: new Date().toISOString(),
          content: { quick_replies: ['仅剩一项'] },
        });
      },
      msgId,
    );
    await seekFrozenAnimations(page, 45);
    const widen45 = await page.evaluate((id) => {
      const bubble = document.querySelector<HTMLElement>(`[data-message-id="${id}"] [data-message-bubble]`)!;
      const shellBox = document.querySelector<HTMLElement>(
        `[data-rewrite-shell="${id}"] [data-rewrite-shell-box]`,
      );
      return {
        afterWidth: bubble.getBoundingClientRect().width,
        afterRight: bubble.getBoundingClientRect().right,
        shellOpacity: shellBox ? parseFloat(getComputedStyle(shellBox).opacity) : 0,
        shellWidth: shellBox ? shellBox.getBoundingClientRect().width : 0,
        nativeBorderColor: getComputedStyle(bubble).borderColor,
      };
    }, msgId);
    expect(widen45.afterWidth).toBeGreaterThan(narrowRestRect.width + 10);
    expect(Math.abs(widen45.shellWidth - narrowRestRect.width)).toBeLessThan(1.5);
    expect(widen45.shellOpacity).toBeGreaterThan(0.95);
    expect(widen45.nativeBorderColor).toBe('rgba(0, 0, 0, 0)');

    let prevWideRight = narrowRestRect.right;
    for (const t of [150, 240, 340]) {
      await seekFrozenAnimations(page, t);
      const st = await page.evaluate((id) => {
        const row = document.querySelector<HTMLElement>(`[data-message-id="${id}"]`)!;
        const md = row.querySelector<HTMLElement>('.vr-markdown')!;
        const shellBox = document.querySelector<HTMLElement>(
          `[data-rewrite-shell="${id}"] [data-rewrite-shell-box]`,
        )!;
        let maxVisRight = 0;
        for (const child of Array.from(md.children)) {
          if (!(child instanceof HTMLElement)) continue;
          if (parseFloat(getComputedStyle(child).opacity) <= 0.1) continue;
          const r = child.getBoundingClientRect();
          const range = document.createRange();
          range.selectNodeContents(child);
          const textRight = range.getBoundingClientRect().right;
          const m = /^inset\(([^)]+)\)/.exec(getComputedStyle(child).clipPath);
          let visRight = textRight;
          if (m) {
            const parts = m[1].trim().split(/\s+/).map((v) => parseFloat(v));
            const rightInset = parts.length === 1 ? parts[0] : parts[1];
            if (Number.isFinite(rightInset)) visRight = Math.min(textRight, r.right - rightInset);
          }
          if (visRight > r.left + 0.5) maxVisRight = Math.max(maxVisRight, visRight);
        }
        return { shellRight: shellBox.getBoundingClientRect().right, maxVisRight };
      }, msgId);
      expect(st.shellRight).toBeGreaterThan(prevWideRight + 0.5);
      expect(st.shellRight).toBeLessThan(widen45.afterRight - 0.5);
      expect(st.maxVisRight).toBeLessThanOrEqual(st.shellRight + 1);
      prevWideRight = st.shellRight;
    }

    await page.evaluate(() => {
      for (const anim of (window as unknown as { __frozenAnims?: Animation[] }).__frozenAnims ?? []) {
        anim.play();
      }
    });
    await expect(page.locator(`[data-message-id="${msgId}"] [data-quick-replies-held]`)).toHaveCount(0, {
      timeout: 2000,
    });

    // Scroll up ~140 px as a reader (leaves tail, row still partly visible near bottom of viewport).
    await page.getByTestId('chat-transcript').evaluate((el) => {
      window.__scrollLab.reader();
      el.scrollTop = Math.max(0, el.scrollTop - 140);
      el.dispatchEvent(new Event('scroll'));
    });
    await page.waitForTimeout(150);

    const scrolledBefore = await page.getByTestId('chat-transcript').evaluate((el) => el.scrollTop);
    await page.evaluate((id) => {
      window.__scrollLab.updateRow(id, {
        text: '开头段保持不变。\n\n上翻状态下改写，画面不动、不淡入、不染色，仅锁按钮。',
        revision: 4,
        revised_at: new Date().toISOString(),
        content: { quick_replies: ['仅剩一项'] },
      });
    }, msgId);
    await page.waitForTimeout(50);

    const scrolledState = await page.evaluate((id) => {
      const scroller = document.querySelector<HTMLElement>('[data-testid="chat-transcript"]')!;
      const row = document.querySelector<HTMLElement>(`[data-message-id="${id}"]`)!;
      return {
        scrollTop: scroller.scrollTop,
        ghostPresent: document.querySelector(`[data-rewrite-ghost="${id}"]`) !== null,
        washCount: row.querySelectorAll('[data-rewrite-wash]').length,
        qrHeld: row.querySelector('[data-quick-replies]')!.hasAttribute('data-quick-replies-held'),
        text: row.textContent ?? '',
      };
    }, msgId);
    expect(Math.abs(scrolledState.scrollTop - scrolledBefore)).toBeLessThan(2);
    expect(scrolledState.ghostPresent).toBe(false);
    expect(scrolledState.washCount).toBe(0);
    expect(scrolledState.qrHeld).toBe(true);
    expect(scrolledState.text).toContain('上翻状态下改写');
  });

  test('A: widening with an unchanged code block clips the code frame at the travelling right edge and leaves no inline transform behind', async ({
    page,
  }) => {
    await openFixture(page, 'reviseLatest=1');

    const codeId = await page.evaluate(() => {
      const row = window.__scrollLab.arrive({
        author: 'agent',
        type: 'result',
        source: 'agent',
        text: '简短说明。\n\n```js\nconst ok = 1;\n```',
        revision: 1,
      });
      return row.id;
    });
    await page.evaluate(() =>
      Promise.all(
        document
          .getAnimations()
          .filter((a) => a.effect?.getComputedTiming().iterations !== Infinity)
          .map((a) => a.finished.catch(() => {})),
      ),
    );

    const beforeCodeRight = await page.evaluate((id) => {
      const row = document.querySelector<HTMLElement>(`[data-message-id="${id}"]`)!;
      const md = row.querySelector<HTMLElement>('.vr-markdown')!;
      const codeBlock = md.querySelector<HTMLElement>('.vr-code-block')!;
      (window as unknown as { __keptCodeBlock?: Element }).__keptCodeBlock = codeBlock;
      return row.querySelector<HTMLElement>('[data-message-bubble]')!.getBoundingClientRect().right;
    }, codeId);

    // Widen the bubble by >80 px with a longer first paragraph while the code block stays unchanged.
    await triggerAndFreezeAnimations(
      page,
      (id: string) => {
        window.__scrollLab.updateRow(id, {
          text: '这一段改写后明显变宽了很多，用来确认未改动的代码块边框绝不会伸出展开中的气泡右边缘。\n\n```js\nconst ok = 1;\n```',
          revision: 2,
          revised_at: new Date().toISOString(),
        });
      },
      codeId,
    );

    for (const t of [45, 150, 220, 310]) {
      await seekFrozenAnimations(page, t);
      const st = await page.evaluate((id) => {
        const row = document.querySelector<HTMLElement>(`[data-message-id="${id}"]`)!;
        const bubble = row.querySelector<HTMLElement>('[data-message-bubble]')!;
        const codeBlock = row.querySelector<HTMLElement>('.vr-code-block')!;
        const shellBox = document.querySelector<HTMLElement>(
          `[data-rewrite-shell="${id}"] [data-rewrite-shell-box]`,
        )!;
        const r = codeBlock.getBoundingClientRect();
        const m = /^inset\(([^)]+)\)/.exec(getComputedStyle(codeBlock).clipPath);
        let visRight = r.right;
        if (m) {
          const parts = m[1].trim().split(/\s+/).map((v) => parseFloat(v));
          const rightInset = parts.length === 1 ? parts[0] : parts[1];
          if (Number.isFinite(rightInset)) visRight = r.right - rightInset;
        }
        return {
          sameCodeNode: codeBlock === (window as unknown as { __keptCodeBlock?: Element }).__keptCodeBlock,
          afterBubbleRight: bubble.getBoundingClientRect().right,
          shellRight: shellBox.getBoundingClientRect().right,
          codeVisRight: visRight,
        };
      }, codeId);
      expect(st.sameCodeNode).toBe(true);
      expect(st.afterBubbleRight).toBeGreaterThan(beforeCodeRight + 40);
      expect(st.codeVisRight).toBeLessThanOrEqual(st.shellRight + 1);
    }

    // Play to completion and verify zero inline `style.transform` left on column, kept code block, or footer.
    await page.evaluate(() => {
      for (const anim of (window as unknown as { __frozenAnims?: Animation[] }).__frozenAnims ?? []) {
        anim.play();
      }
    });
    await page.evaluate(() =>
      Promise.all(
        document
          .getAnimations()
          .filter((a) => a.effect?.getComputedTiming().iterations !== Infinity)
          .map((a) => a.finished.catch(() => {})),
      ),
    );
    const leftover = await page.evaluate((id) => {
      const row = document.querySelector<HTMLElement>(`[data-message-id="${id}"]`)!;
      const column = row.parentElement!;
      const codeBlock = row.querySelector<HTMLElement>('.vr-code-block')!;
      const timeEl = row.querySelector<HTMLElement>('[data-message-time]');
      return {
        columnTransform: column.style.transform,
        codeTransform: codeBlock.style.transform,
        timeTransform: timeEl?.style.transform ?? '',
        shellRemaining: document.querySelector(`[data-rewrite-shell="${id}"]`) !== null,
      };
    }, codeId);
    expect(leftover.columnTransform).toBe('');
    expect(leftover.codeTransform).toBe('');
    expect(leftover.timeTransform).toBe('');
    expect(leftover.shellRemaining).toBe(false);
  });

  test('A: shrink WITH unchanged last paragraph keeps it inside the travelling lower cap; grow WITH file attachment keeps attachment inside bubble; second rewrite mid-swap keeps bubble outline opaque', async ({
    page,
  }) => {
    await openFixture(page, 'reviseLatest=1');

    // 1. Shrink WITH an unchanged LAST paragraph: 4 paragraphs -> 2 paragraphs (last unchanged).
    const shrinkId = await page.evaluate(() => {
      const row = window.__scrollLab.arrive({
        author: 'agent',
        type: 'result',
        source: 'agent',
        text: '旧第一段：配置核对已完成。\n\n旧第二段：这里原本写了较长的排查说明，占了两三行高度，方便改写后明显收缩。\n\n旧第三段：这一段也会被合并精简掉。\n\n末尾不变段：接口兼容层无需改动。',
        revision: 1,
        content: { quick_replies: ['确认打包', '再核对'] },
      });
      return row.id;
    });
    await page.evaluate(() =>
      Promise.all(
        document
          .getAnimations()
          .filter((a) => a.effect?.getComputedTiming().iterations !== Infinity)
          .map((a) => a.finished.catch(() => {})),
      ),
    );

    await triggerAndFreezeAnimations(
      page,
      (id: string) => {
        window.__scrollLab.updateRow(id, {
          text: '精简后的一句话说明。\n\n末尾不变段：接口兼容层无需改动。',
          revision: 2,
          revised_at: new Date().toISOString(),
          content: { quick_replies: ['确认打包', '稍后发'] },
        });
      },
      shrinkId,
    );

    for (const t of [45, 100, 160, 250, 440]) {
      await seekFrozenAnimations(page, t);
      const st = await page.evaluate((id) => {
        const row = document.querySelector<HTMLElement>(`[data-message-id="${id}"]`)!;
        const md = row.querySelector<HTMLElement>('.vr-markdown')!;
        const lastP = md.children[md.children.length - 1] as HTMLElement;
        const shellBox = document.querySelector<HTMLElement>(
          `[data-rewrite-shell="${id}"] [data-rewrite-shell-box]`,
        );
        return {
          lastBottom: lastP.getBoundingClientRect().bottom,
          shellBottom: shellBox ? shellBox.getBoundingClientRect().bottom : 0,
        };
      }, shrinkId);
      expect(st.shellBottom).toBeGreaterThan(0);
      expect(st.lastBottom).toBeLessThanOrEqual(st.shellBottom + 1.5);
    }

    await page.evaluate(() => {
      for (const anim of (window as unknown as { __frozenAnims?: Animation[] }).__frozenAnims ?? []) {
        anim.play();
      }
    });
    await page.evaluate(() =>
      Promise.all(
        document
          .getAnimations()
          .filter((a) => a.effect?.getComputedTiming().iterations !== Infinity)
          .map((a) => a.finished.catch(() => {})),
      ),
    );

    // 2. Grow WITH a file attachment inside the bubble: attachment moves with edge & new text clips above it.
    const fileId = await page.evaluate(() => {
      const row = window.__scrollLab.arrive({
        author: 'agent',
        type: 'result',
        source: 'agent',
        text: '附上初版发版说明。',
        revision: 1,
        content: {
          attachments: [
            {
              kind: 'file',
              name: 'release-checklist.pdf',
              media_token: 'tok_release_pdf',
              size_bytes: 24576,
              mime: 'application/pdf',
            },
          ],
        },
      });
      return row.id;
    });
    await page.evaluate(() =>
      Promise.all(
        document
          .getAnimations()
          .filter((a) => a.effect?.getComputedTiming().iterations !== Infinity)
          .map((a) => a.finished.catch(() => {})),
      ),
    );

    await triggerAndFreezeAnimations(
      page,
      (id: string) => {
        window.__scrollLab.updateRow(id, {
          text: '更新后的发版说明第一段，补充了回归时间窗口。\n\n第二段：新增桌面端自更新与移动端直达验证记录。\n\n第三段：所有必检项已全部通过，可直接参考下方附件。\n\n第四段：如有疑问随时告诉我。',
          revision: 2,
          revised_at: new Date().toISOString(),
          content: {
            attachments: [
              {
                kind: 'file',
                name: 'release-checklist.pdf',
                media_token: 'tok_release_pdf',
                size_bytes: 24576,
                mime: 'application/pdf',
              },
            ],
          },
        });
      },
      fileId,
    );

    for (const t of [0, 45, 120, 220, 350]) {
      await seekFrozenAnimations(page, t);
      const st = await page.evaluate((id) => {
        const row = document.querySelector<HTMLElement>(`[data-message-id="${id}"]`)!;
        const att = row.querySelector<HTMLElement>('[data-message-attachments]')!;
        const md = row.querySelector<HTMLElement>('.vr-markdown')!;
        const shellBox = document.querySelector<HTMLElement>(
          `[data-rewrite-shell="${id}"] [data-rewrite-shell-box]`,
        );
        let maxVisTextBottom = 0;
        for (const child of Array.from(md.children)) {
          if (!(child instanceof HTMLElement)) continue;
          if (parseFloat(getComputedStyle(child).opacity) <= 0.1) continue;
          const r = child.getBoundingClientRect();
          const m = /^inset\(([^)]+)\)/.exec(getComputedStyle(child).clipPath);
          let visBottom = r.bottom;
          if (m) {
            const parts = m[1].trim().split(/\s+/).map((v) => parseFloat(v));
            const bi = parts.length === 1 ? parts[0] : parts.length === 2 ? parts[0] : parts[2];
            if (Number.isFinite(bi)) visBottom = r.bottom - bi;
          }
          if (visBottom > r.top + 0.5) maxVisTextBottom = Math.max(maxVisTextBottom, visBottom);
        }
        return {
          attTop: att.getBoundingClientRect().top,
          attBottom: att.getBoundingClientRect().bottom,
          shellBottom: shellBox ? shellBox.getBoundingClientRect().bottom : 0,
          maxVisTextBottom,
        };
      }, fileId);
      expect(st.attBottom).toBeLessThanOrEqual(st.shellBottom + 1.5);
      if (st.maxVisTextBottom > 0) {
        expect(st.maxVisTextBottom).toBeLessThanOrEqual(st.attTop + 0.5);
      }
    }

    // 3. Second rewrite mid-swap (while first swap is still paused & bubble is transparent):
    //    new travelling shell MUST still have non-transparent fill and border at t = 45 ms!
    //    A fourth glide within a second lands without one (BURST_GLIDES): the first swap, paused, waits that out.
    await page.waitForTimeout(1_050);
    await triggerAndFreezeAnimations(
      page,
      (id: string) => {
        window.__scrollLab.updateRow(id, {
          text: '第三次快速改写，检查气泡轮廓不会继承透明色。',
          revision: 3,
          revised_at: new Date().toISOString(),
          content: {},
        });
      },
      fileId,
    );
    await seekFrozenAnimations(page, 45);
    const midSecond = await page.evaluate((id) => {
      const shellBox = document.querySelector<HTMLElement>(
        `[data-rewrite-shell="${id}"] [data-rewrite-shell-box]`,
      );
      const s = shellBox ? getComputedStyle(shellBox) : null;
      return {
        bg: s?.backgroundColor ?? 'rgba(0, 0, 0, 0)',
        border: s?.borderColor ?? 'rgba(0, 0, 0, 0)',
      };
    }, fileId);
    expect(midSecond.bg).not.toBe('rgba(0, 0, 0, 0)');
    expect(midSecond.border).not.toBe('rgba(0, 0, 0, 0)');
  });

  test('A: reduced motion swaps words at once with 3s pale mint wash on changed paragraphs and keeps button hold', async ({
    page,
  }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await openFixture(page, 'reviseLatest=1');

    const msgId = await page.evaluate(() => {
      const row = window.__scrollLab.arrive({
        author: 'agent',
        type: 'result',
        source: 'agent',
        text: '第一段不变。\n\n旧的第二段。',
        revision: 1,
        content: { quick_replies: ['确认', '取消'] },
      });
      return row.id;
    });
    await page.evaluate(() => Promise.all(document.getAnimations().map((a) => a.finished.catch(() => {}))));

    await triggerAndFreezeAnimations(
      page,
      (id: string) => {
        window.__scrollLab.updateRow(id, {
          text: '第一段不变。\n\n新的第二段文案。',
          revision: 2,
          revised_at: new Date().toISOString(),
          content: { quick_replies: ['确认', '取消'] },
        });
      },
      msgId,
    );

    await seekFrozenAnimations(page, 0);
    const at0 = await page.evaluate((id) => {
      const row = document.querySelector<HTMLElement>(`[data-message-id="${id}"]`)!;
      const md = row.querySelector<HTMLElement>('.vr-markdown')!;
      const washes = Array.from(md.querySelectorAll<HTMLElement>('[data-rewrite-wash]'));
      return {
        ghostPresent: document.querySelector(`[data-rewrite-ghost="${id}"]`) !== null,
        newOpacity: parseFloat(getComputedStyle(md.children[1]).opacity),
        washCount: washes.length,
        washOpacity: washes[0] ? parseFloat(getComputedStyle(washes[0]).opacity) : 0,
        startHasWash: md.children[0].querySelector('[data-rewrite-wash]') !== null,
        qrHeld: row.querySelector('[data-quick-replies]')!.hasAttribute('data-quick-replies-held'),
      };
    }, msgId);

    expect(at0.ghostPresent).toBe(false);
    expect(at0.newOpacity).toBe(1);
    expect(at0.washCount).toBe(1);
    expect(at0.washOpacity).toBeGreaterThan(0.95);
    expect(at0.startHasWash).toBe(false);
    expect(at0.qrHeld).toBe(true);

    await seekFrozenAnimations(page, 1500);
    const washMid = await page.evaluate(() => {
      const w = document.querySelector<HTMLElement>('[data-rewrite-wash]');
      return w ? parseFloat(getComputedStyle(w).opacity) : -1;
    });
    expect(washMid).toBeGreaterThan(0.05);
    expect(washMid).toBeLessThan(0.8);

    await seekFrozenAnimations(page, 3100);
    const washEnd = await page.evaluate(() => {
      const w = document.querySelector<HTMLElement>('[data-rewrite-wash]');
      return w ? parseFloat(getComputedStyle(w).opacity) : 0;
    });
    expect(washEnd).toBe(0);
  });

  test('A: live withdrawal fades bubble and buttons together and leaves head', async ({ page }) => {
    await openFixture(page, 'reviseLatest=1');

    const msgId = await page.evaluate(() => {
      const row = window.__scrollLab.arrive({
        author: 'agent',
        type: 'result',
        source: 'agent',
        text: '待撤回的一条消息。',
        revision: 1,
        content: { quick_replies: ['选项一'] },
      });
      return row.id;
    });
    await page.evaluate(() => Promise.all(document.getAnimations().map((a) => a.finished.catch(() => {}))));

    await triggerAndFreezeAnimations(
      page,
      (id: string) => {
        window.__scrollLab.updateRow(id, {
          text: '',
          revision: 2,
          revised_at: new Date().toISOString(),
          withdrawn: true,
          content: {},
        });
      },
      msgId,
    );

    await seekFrozenAnimations(page, 0);
    const w0 = await page.evaluate((id) => {
      const ghost = document.querySelector<HTMLElement>(`[data-rewrite-ghost="${id}"]`);
      const row = document.querySelector<HTMLElement>(`[data-message-id="${id}"]`)!;
      return {
        ghostOpacity: ghost ? parseFloat(getComputedStyle(ghost).opacity) : 0,
        ghostHasText: ghost?.textContent?.includes('待撤回的一条消息。') ?? false,
        ghostHasBtn: ghost?.textContent?.includes('选项一') ?? false,
        hasWithdrawnMark: row.querySelector('[data-message-withdrawn]') !== null,
        hasBubble: row.querySelector('[data-message-bubble]') !== null,
      };
    }, msgId);
    expect(w0.ghostOpacity).toBeGreaterThan(0.95);
    expect(w0.ghostHasText).toBe(true);
    expect(w0.ghostHasBtn).toBe(true);
    expect(w0.hasWithdrawnMark).toBe(true);
    expect(w0.hasBubble).toBe(false);

    await seekFrozenAnimations(page, 120);
    const w120 = await page.evaluate((id) => {
      const ghost = document.querySelector<HTMLElement>(`[data-rewrite-ghost="${id}"]`);
      return ghost ? parseFloat(getComputedStyle(ghost).opacity) : 0;
    }, msgId);
    expect(w120).toBe(0);
  });

  test('B: working dots fade in place first (fast, exit) before conversation glides down (350ms, move), also with switch off', async ({
    page,
  }) => {
    // Switch OFF on purpose: B also applies with the switch off (e.g. after Stop).
    await openFixture(page, 'running=1');
    await expect(page.locator('[data-transcript-working]')).toBeVisible();
    await page.evaluate(() =>
      Promise.all(
        document
          .getAnimations()
          .filter((a) => a.effect?.getComputedTiming().iterations !== Infinity)
          .map((a) => a.finished.catch(() => {})),
      ),
    );

    const beforeRowTop = await page.evaluate(() => {
      const rows = document.querySelectorAll<HTMLElement>('[data-message-id]');
      const last = rows[rows.length - 1]!;
      return last.getBoundingClientRect().top;
    });

    // Turn ends with NO new message -> working bubble leaves alone.
    const frozen = await triggerAndFreezeAnimations(
      page,
      () => {
        window.__scrollLab.turn('end');
      },
      undefined,
    );
    expect(frozen.count).toBeGreaterThan(0);

    const sampleDots = async (t: number) => {
      await seekFrozenAnimations(page, t);
      return page.evaluate(() => {
        const rows = document.querySelectorAll<HTMLElement>('[data-message-id]');
        const last = rows[rows.length - 1]!;
        const column = last.parentElement!;
        const transform = getComputedStyle(column).transform;
        const ty = transform && transform !== 'none' ? new DOMMatrixReadOnly(transform).m42 : 0;
        // The departing working ghost is the last non-message child appended to column with absolute positioning.
        const ghosts = Array.from(column.children).filter(
          (c) => c instanceof HTMLElement && c.style.position === 'absolute' && !c.hasAttribute('data-message-id'),
        ) as HTMLElement[];
        const ghost = ghosts[ghosts.length - 1] ?? null;
        return {
          lastTop: last.getBoundingClientRect().top,
          columnTy: ty,
          ghostOpacity: ghost ? parseFloat(getComputedStyle(ghost).opacity) : 0,
          ghostTop: ghost ? ghost.getBoundingClientRect().top : null,
        };
      });
    };

    // t = 0 ms: dots ghost full, column held at negative offset so conversation has NOT moved yet.
    const d0 = await sampleDots(0);
    expect(d0.ghostOpacity).toBeGreaterThan(0.95);
    expect(d0.columnTy).toBeLessThan(-10);
    expect(Math.abs(d0.lastTop - beforeRowTop)).toBeLessThan(2);

    // t = 75 ms: dots are fading IN PLACE (same top, column still held at exact t=0 offset!).
    const d75 = await sampleDots(75);
    expect(d75.ghostOpacity).toBeGreaterThan(0.1);
    expect(d75.ghostOpacity).toBeLessThan(0.95);
    expect(Math.abs(d75.columnTy - d0.columnTy)).toBeLessThan(0.5);
    expect(Math.abs((d75.ghostTop ?? 0) - (d0.ghostTop ?? 0))).toBeLessThan(0.5);

    // t = 250 ms: dots are completely faded (0), conversation is gliding smoothly toward 0.
    const d250 = await sampleDots(250);
    expect(d250.ghostOpacity).toBe(0);
    expect(d250.columnTy).toBeGreaterThan(d0.columnTy + 5);
    expect(d250.columnTy).toBeLessThan(-2);

    // t = 520 ms: glide has settled cleanly at 0.
    const d520 = await sampleDots(520);
    expect(Math.abs(d520.columnTy)).toBeLessThan(0.5);
  });

  test('B+A: glide taken over by dots leaving during a swap does not cancel swap wash/fades or shorten hold', async ({
    page,
  }) => {
    await openFixture(page, 'reviseLatest=1');
    const msgId = await page.evaluate(() => {
      const row = window.__scrollLab.arrive({
        author: 'agent',
        type: 'result',
        source: 'agent',
        text: '旧文案一行。',
        revision: 1,
        content: { quick_replies: ['确认', '取消'] },
      });
      return row.id;
    });
    await page.evaluate(() =>
      Promise.all(
        document
          .getAnimations()
          .filter((a) => a.effect?.getComputedTiming().iterations !== Infinity)
          .map((a) => a.finished.catch(() => {})),
      ),
    );
    await page.evaluate(() => window.__scrollLab.turn('start'));
    await expect(page.locator('[data-transcript-working]')).toBeVisible();
    await page.evaluate(() =>
      Promise.all(
        document
          .getAnimations()
          .filter((a) => a.effect?.getComputedTiming().iterations !== Infinity)
          .map((a) => a.finished.catch(() => {})),
      ),
    );

    // Live rewrite grows the bubble (starts column glide + wash + button hold).
    await page.evaluate((id) => {
      window.__scrollLab.updateRow(id, {
        text: '改写后的第一段。\n\n改写后的第二段，让气泡明显变高。',
        revision: 2,
        revised_at: new Date().toISOString(),
        content: { quick_replies: ['确认', '取消'] },
      });
    }, msgId);
    await page.waitForTimeout(100);

    // Dots leave 100 ms into the swap (takes over column glide): wash MUST stay alive,
    // replacing glide MUST NOT be delayed 150 ms, and buttons MUST still be held!
    await page.evaluate(() => window.__scrollLab.turn('end'));
    await page.waitForTimeout(60);

    const midState = await page.evaluate((id) => {
      const row = document.querySelector<HTMLElement>(`[data-message-id="${id}"]`)!;
      const column = row.parentElement!;
      const wash = row.querySelector<HTMLElement>('[data-rewrite-wash]');
      const glideAnim = column.getAnimations().find((a) => a.id === 'transcript-glide');
      return {
        qrHeld: row.querySelector('[data-quick-replies]')!.hasAttribute('data-quick-replies-held'),
        washPresent: wash !== null,
        washOpacity: wash ? parseFloat(getComputedStyle(wash).opacity) : 0,
        glideDelay: glideAnim ? Number(glideAnim.effect?.getTiming().delay ?? 0) : 0,
      };
    }, msgId);
    expect(midState.qrHeld).toBe(true);
    expect(midState.washPresent).toBe(true);
    expect(midState.washOpacity).toBeGreaterThan(0.5);
    expect(midState.glideDelay).toBe(0);
  });

  test('C: CDP real touch-lift clicks across revision swap or message shift send nothing and do not lock', async ({
    page,
    browserName,
  }) => {
    test.skip(browserName !== 'chromium', 'CDP touch dispatch is Chromium-only');
    const cdp = await page.context().newCDPSession(page);

    // Case 1 (switch ON): finger down on rev-1 button -> live rewrite -> hold finishes -> finger lifts.
    await openFixture(page, 'reviseLatest=1');
    const m1Id = await page.evaluate(() => {
      const row = window.__scrollLab.arrive({
        author: 'agent',
        type: 'result',
        source: 'agent',
        text: '第一版确认文案。',
        revision: 1,
        content: { quick_replies: ['用浅色', '用深色'] },
      });
      return row.id;
    });
    await page.evaluate(() => Promise.all(document.getAnimations().map((a) => a.finished.catch(() => {}))));
    const btn1 = page.locator(`[data-message-id="${m1Id}"] [data-quick-replies] button`).first();
    const box1 = (await btn1.boundingBox())!;
    const x1 = box1.x + box1.width / 2;
    const y1 = box1.y + box1.height / 2;

    await cdp.send('Input.dispatchTouchEvent', {
      type: 'touchStart',
      touchPoints: [{ x: x1, y: y1, id: 1 }],
    });

    await page.evaluate((id) => {
      window.__scrollLab.updateRow(id, {
        text: '第二版确认文案！',
        revision: 2,
        revised_at: new Date().toISOString(),
        content: { quick_replies: ['用浅色', '用深色'] },
      });
    }, m1Id);

    // Wait for the ~530 ms hold to unlock while the finger is still resting.
    await expect(page.locator(`[data-message-id="${m1Id}"] [data-quick-replies-held]`)).toHaveCount(0, {
      timeout: 2000,
    });
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    await page.waitForTimeout(250);

    expect(await page.evaluate(() => window.__scrollLab.sentMessages())).toHaveLength(0);
    await expect(btn1).toBeEnabled();

    // Positive control: a fresh touch starting AND ending on the rev-2 button works.
    const box1After = (await btn1.boundingBox())!;
    const x1a = box1After.x + box1After.width / 2;
    const y1a = box1After.y + box1After.height / 2;
    await cdp.send('Input.dispatchTouchEvent', {
      type: 'touchStart',
      touchPoints: [{ x: x1a, y: y1a, id: 2 }],
    });
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    await expect.poll(() => page.evaluate(() => window.__scrollLab.sentMessages().length)).toBe(1);

    // Case 2 (switch OFF): finger down on message A's button -> message B slides under finger -> finger lifts.
    await openFixture(page, '');
    const mAId = await page.evaluate(() => {
      const row = window.__scrollLab.arrive({
        author: 'agent',
        type: 'result',
        source: 'agent',
        text: '消息 A：旧问题。',
        content: { quick_replies: ['旧按钮一', '旧按钮二'] },
      });
      return row.id;
    });
    await page.evaluate(() => Promise.all(document.getAnimations().map((a) => a.finished.catch(() => {}))));
    const btnA = page.locator(`[data-message-id="${mAId}"] [data-quick-replies] button`).first();
    const boxA = (await btnA.boundingBox())!;
    const x2 = boxA.x + boxA.width / 2;
    const y2 = boxA.y + boxA.height / 2;

    await cdp.send('Input.dispatchTouchEvent', {
      type: 'touchStart',
      touchPoints: [{ x: x2, y: y2, id: 3 }],
    });

    const mBId = await page.evaluate(() => {
      const row = window.__scrollLab.arrive({
        author: 'agent',
        type: 'result',
        source: 'agent',
        text: '消息 B：全新的操作确认。',
        content: { quick_replies: ['危险操作', '取消'] },
      });
      return row.id;
    });
    await page.evaluate(() => Promise.all(document.getAnimations().map((a) => a.finished.catch(() => {}))));

    // Verify B's button really sits under (x2, y2) before lifting the finger.
    const underFinger = await page.evaluate(
      ({ x, y }) => document.elementFromPoint(x, y)?.textContent?.trim() ?? null,
      { x: x2, y: y2 },
    );
    expect(underFinger).toBe('危险操作');

    await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    await page.waitForTimeout(250);

    expect(await page.evaluate(() => window.__scrollLab.sentMessages())).toHaveLength(0);
    await expect(page.locator(`[data-message-id="${mBId}"] [data-quick-replies] button`).first()).toBeEnabled();
  });
});
