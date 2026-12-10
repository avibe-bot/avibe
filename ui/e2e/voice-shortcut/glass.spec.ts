import { expect, test } from '../support/browserTest';

// Guards the VoiceArcOverlay frosted-glass contract on both Chromium and WebKit:
// 1. Structural (Chromium + WebKit):
//    - No ancestor between a target disc/halo and <body> creates a WebKit Backdrop Root
//      (`isolation: isolate`, `opacity < 1`, `filter`, or `overflow: hidden|clip` on the
//      fixed overlay).
//    - Every disc face and all three concentric progressive halo rings expose a live
//      `backdrop-filter` / `-webkit-backdrop-filter` blur, and untargeted discs stay at
//      `opacity: 1` (never fading the backdrop-filter shell itself).
//    - Across 1x, 2x, and 3x DPR — including untargeted discs scaled to 0.94 — every halo
//      ring's radial mask reaches full opacity strictly INSIDE the rendered disc rim (31 px
//      vs 34 px at rest / 31.96 px at scale 0.94) and stays concentric with the disc, so no
//      unblurred gap can open between the disc border and the halo.
// 2. Pixel proof (Chromium; Linux CI WPE WebKit skips `backdrop-filter` in headless
//    containers, while real Apple WebKit was verified live on iPhone via the Show Page):
//    toggling `backdrop-filter: none` measurably changes rendered pixels inside the Cancel
//    disc and progressive halo over dense conversation text in both light and dark themes.
test.describe('VoiceArcOverlay frosted glass', () => {
  test.use({ viewport: { width: 390, height: 844 } });

  for (const theme of ['light', 'dark'] as const) {
    for (const phase of ['recording', 'target', 'locked', 'armed'] as const) {
      test(`keeps backdrop-filter free of Backdrop Roots (${theme}, ${phase})`, async ({ page }) => {
        await page.goto(`/e2e/voice-shortcut/fixture.html?surface=glass&theme=${theme}&phase=${phase}&lang=zh`);
        const cancelTarget = page.locator('[data-voice-target="cancel"]');
        await expect(cancelTarget).toBeVisible();
        await page.evaluate(async () => {
          const describe = (anim: Animation) => {
            const timing = anim.effect?.getTiming();
            const computed = anim.effect?.getComputedTiming();
            const target = (anim.effect as KeyframeEffect | null)?.target as Element | null;
            return {
              kind: anim.constructor?.name ?? 'Animation',
              animationName: 'animationName' in anim ? (anim as CSSAnimation).animationName : undefined,
              transitionProperty: 'transitionProperty' in anim ? (anim as CSSTransition).transitionProperty : undefined,
              target: target ? `${target.tagName.toLowerCase()}.${String(target.className)}` : null,
              playState: anim.playState,
              pending: anim.pending,
              currentTime: anim.currentTime,
              startTime: anim.startTime,
              duration: timing?.duration,
              iterations: timing?.iterations,
              iterationsIsInfinity: timing?.iterations === Infinity,
              computedIterations: computed?.iterations,
              delay: timing?.delay,
            };
          };
          const allBefore = document.getAnimations().map(describe);
          const finite = document.getAnimations().filter(
            (anim) => anim.effect?.getTiming().iterations !== Infinity,
          );
          const settled = await Promise.race([
            Promise.allSettled(finite.map((anim) => anim.finished)).then(() => 'finished' as const),
            new Promise<'timeout'>((resolve) => setTimeout(() => resolve('timeout'), 5000)),
          ]);
          const rafFrames = await new Promise<number>((resolve) => {
            let count = 0;
            let active = true;
            const tick = () => {
              if (!active) return;
              count += 1;
              requestAnimationFrame(tick);
            };
            requestAnimationFrame(tick);
            setTimeout(() => {
              active = false;
              resolve(count);
            }, 500);
          });
          if (settled === 'timeout' || rafFrames === 0) {
            const allAfter = document.getAnimations().map(describe);
            throw new Error(
              `GLASS_WEBKIT_DIAG query=${location.search} dpr=${window.devicePixelRatio} settled=${settled} visibility=${document.visibilityState} hidden=${document.hidden} rafFrames500ms=${rafFrames} finiteCount=${finite.length} before=${JSON.stringify(allBefore)} after=${JSON.stringify(allAfter)}`,
            );
          }
          await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
        });

        const audit = await page.evaluate(() => {
          const targets = Array.from(document.querySelectorAll<HTMLElement>('[data-voice-target]'));
          return targets.map((wrapper) => {
            const disc = wrapper.querySelector<HTMLElement>('.voice-target-disc');
            const halos = [
              wrapper.querySelector<HTMLElement>('.voice-target-halo'),
              wrapper.querySelector<HTMLElement>('.voice-target-halo-mid'),
              wrapper.querySelector<HTMLElement>('.voice-target-halo-outer'),
            ];
            const ancestors: { tag: string; isolation: string; opacity: string; filter: string; overflow: string }[] = [];
            let cur: HTMLElement | null = wrapper;
            while (cur && cur !== document.body && cur !== document.documentElement) {
              const s = getComputedStyle(cur);
              ancestors.push({
                tag: cur.tagName.toLowerCase(),
                isolation: s.isolation,
                opacity: s.opacity,
                filter: s.filter,
                overflow: `${s.overflowX}/${s.overflowY}`,
              });
              cur = cur.parentElement;
            }
            const discStyle = disc ? getComputedStyle(disc) : null;
            const haloInfo = halos.map((el) => {
              if (!el) return null;
              const s = getComputedStyle(el);
              const rect = el.getBoundingClientRect();
              return {
                className: el.className,
                backdrop: s.backdropFilter || s.getPropertyValue('-webkit-backdrop-filter'),
                mask: s.maskImage || s.getPropertyValue('-webkit-mask-image'),
                width: rect.width,
                height: rect.height,
              };
            });
            return {
              target: wrapper.dataset.voiceTarget ?? '',
              ancestors,
              discBackdrop: discStyle ? (discStyle.backdropFilter || discStyle.getPropertyValue('-webkit-backdrop-filter')) : '',
              discBg: discStyle?.backgroundColor ?? '',
              discOpacity: discStyle ? Number(discStyle.opacity) : 0,
              halos: haloInfo,
            };
          });
        });

        expect(audit.length).toBe(3);
        for (const item of audit) {
          for (const anc of item.ancestors) {
            expect(anc.isolation, `${item.target} ancestor <${anc.tag}> must not isolate`).not.toBe('isolate');
            expect(Number(anc.opacity), `${item.target} ancestor <${anc.tag}> opacity`).toBe(1);
            expect(anc.filter, `${item.target} ancestor <${anc.tag}> filter`).toBe('none');
            expect(anc.overflow, `${item.target} ancestor <${anc.tag}> overflow`).toBe('visible/visible');
          }
          expect(item.discOpacity, `${item.target} disc keeps full opacity (no backdrop-filter dimming)`).toBe(1);
          expect(item.discBackdrop, `${item.target} disc backdrop-filter`).toContain('blur(');
          expect(item.halos.every(Boolean), `${item.target} renders all 3 concentric halo rings`).toBe(true);
          for (const halo of item.halos) {
            expect(halo!.backdrop, `${item.target} ${halo!.className} backdrop-filter`).toContain('blur(');
            expect(halo!.mask, `${item.target} ${halo!.className} radial mask`).toContain('radial-gradient(');
          }
          expect(item.halos[2]!.width, `${item.target} outer halo width`).toBeGreaterThanOrEqual(158);
          expect(item.halos[2]!.height, `${item.target} outer halo height`).toBeGreaterThanOrEqual(158);
          // Disc background must remain semi-transparent (alpha < 0.7 in either rgba() or color(srgb)).
          const alphaMatch = item.discBg.match(/(?:rgba\(\s*[\d.]+\s*,\s*[\d.]+\s*,\s*[\d.]+\s*,\s*([\d.]+)\s*\)|color\(\s*srgb\s+[\d.]+\s+[\d.]+\s+[\d.]+\s*\/\s*([\d.]+)\s*\))/i);
          expect(alphaMatch, `${item.target} disc background should be translucent: ${item.discBg}`).not.toBeNull();
          const alpha = Number(alphaMatch![1] ?? alphaMatch![2]);
          expect(alpha, `${item.target} disc alpha`).toBeGreaterThan(0);
          expect(alpha, `${item.target} disc alpha`).toBeLessThan(0.7);
        }
      });
    }

    test(`renders measurably blurred pixels over conversation text on Chromium (${theme})`, async ({ page, browserName }) => {
      test.skip(browserName !== 'chromium', 'Linux CI WPE WebKit skips backdrop-filter in headless containers');
      await page.goto(`/e2e/voice-shortcut/fixture.html?surface=glass&theme=${theme}&phase=locked&lang=zh`);
      const cancelTarget = page.locator('[data-voice-target="cancel"]');
      await expect(cancelTarget).toBeVisible();
      await page.evaluate(async () => {
        const finite = document.getAnimations().filter(
          (anim) => anim.effect?.getTiming().iterations !== Infinity,
        );
        await Promise.allSettled(finite.map((anim) => anim.finished));
        await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
      });

      const box = await cancelTarget.boundingBox();
      expect(box).not.toBeNull();
      const clip = {
        x: Math.max(0, Math.floor(box!.x - 36)),
        y: Math.max(0, Math.floor(box!.y - 36)),
        width: Math.ceil(box!.width + 72),
        height: Math.ceil(box!.height + 72),
      };

      const withBlur = await page.screenshot({ clip, animations: 'disabled' });
      await page.addStyleTag({
        content: `
          .voice-target-disc,
          .voice-target-halo,
          .voice-target-halo-mid,
          .voice-target-halo-outer {
            -webkit-backdrop-filter: none !important;
            backdrop-filter: none !important;
          }
        `,
      });
      await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
      const withoutBlur = await page.screenshot({ clip, animations: 'disabled' });

      expect(Buffer.compare(withBlur, withoutBlur)).not.toBe(0);
    });
  }

  // Verify the gapless rim-overlap geometry at 1x, 2x, and 3x DPR — including untargeted discs
  // scaled to 0.94 (`target` state: Lock active 1.18, Cancel & Edit untargeted 0.94).
  for (const dpr of [1, 2, 3] as const) {
    test(`halo starts strictly under the disc rim with zero gap at ${dpr}x DPR (including 0.94 scale)`, async ({ browser, baseURL }) => {
      const context = await browser.newContext({
        viewport: { width: 390, height: 844 },
        deviceScaleFactor: dpr,
      });
      try {
        const page = await context.newPage();
        await page.goto(`${baseURL}/e2e/voice-shortcut/fixture.html?surface=glass&theme=dark&phase=target&lang=zh`);
        await expect(page.locator('[data-voice-target="cancel"]')).toBeVisible();
        await page.evaluate(async () => {
          const describe = (anim: Animation) => {
            const timing = anim.effect?.getTiming();
            const computed = anim.effect?.getComputedTiming();
            const target = (anim.effect as KeyframeEffect | null)?.target as Element | null;
            return {
              kind: anim.constructor?.name ?? 'Animation',
              animationName: 'animationName' in anim ? (anim as CSSAnimation).animationName : undefined,
              transitionProperty: 'transitionProperty' in anim ? (anim as CSSTransition).transitionProperty : undefined,
              target: target ? `${target.tagName.toLowerCase()}.${String(target.className)}` : null,
              playState: anim.playState,
              pending: anim.pending,
              currentTime: anim.currentTime,
              startTime: anim.startTime,
              duration: timing?.duration,
              iterations: timing?.iterations,
              iterationsIsInfinity: timing?.iterations === Infinity,
              computedIterations: computed?.iterations,
              delay: timing?.delay,
            };
          };
          const allBefore = document.getAnimations().map(describe);
          const finite = document.getAnimations().filter(
            (anim) => anim.effect?.getTiming().iterations !== Infinity,
          );
          const settled = await Promise.race([
            Promise.allSettled(finite.map((anim) => anim.finished)).then(() => 'finished' as const),
            new Promise<'timeout'>((resolve) => setTimeout(() => resolve('timeout'), 5000)),
          ]);
          const rafFrames = await new Promise<number>((resolve) => {
            let count = 0;
            let active = true;
            const tick = () => {
              if (!active) return;
              count += 1;
              requestAnimationFrame(tick);
            };
            requestAnimationFrame(tick);
            setTimeout(() => {
              active = false;
              resolve(count);
            }, 500);
          });
          if (settled === 'timeout' || rafFrames === 0) {
            const allAfter = document.getAnimations().map(describe);
            throw new Error(
              `GLASS_WEBKIT_DIAG query=${location.search} dpr=${window.devicePixelRatio} settled=${settled} visibility=${document.visibilityState} hidden=${document.hidden} rafFrames500ms=${rafFrames} finiteCount=${finite.length} before=${JSON.stringify(allBefore)} after=${JSON.stringify(allAfter)}`,
            );
          }
          await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
        });

        const geometry = await page.evaluate(() => {
          const targets = Array.from(document.querySelectorAll<HTMLElement>('[data-voice-target]'));
          return targets.map((wrapper) => {
            const disc = wrapper.querySelector<HTMLElement>('.voice-target-disc')!;
            const discRect = disc.getBoundingClientRect();
            const discCx = discRect.left + discRect.width / 2;
            const discCy = discRect.top + discRect.height / 2;
            const discRadius = discRect.width / 2;
            const rings = ['.voice-target-halo', '.voice-target-halo-mid', '.voice-target-halo-outer'].map((sel) => {
              const el = wrapper.querySelector<HTMLElement>(sel)!;
              const s = getComputedStyle(el);
              const rect = el.getBoundingClientRect();
              const mask = s.maskImage || s.getPropertyValue('-webkit-mask-image');
              // Extract the first opaque black stop radius in px across Chromium & WebKit serializations.
              const opaqueMatch = mask.match(/(?:rgb\(\s*0,\s*0,\s*0\s*\)|#000(?:000)?|black)\s+([\d.]+)px/i);
              return {
                sel,
                cx: rect.left + rect.width / 2,
                cy: rect.top + rect.height / 2,
                radius: rect.width / 2,
                opaqueStartPx: opaqueMatch ? Number(opaqueMatch[1]) : null,
                mask,
              };
            });
            return {
              target: wrapper.dataset.voiceTarget ?? '',
              active: wrapper.dataset.voiceActive === 'true',
              discRadius,
              discCx,
              discCy,
              rings,
            };
          });
        });

        expect(geometry.length).toBe(3);
        const cancel = geometry.find((g) => g.target === 'cancel')!;
        const lock = geometry.find((g) => g.target === 'lock')!;
        // Confirm the fixture actually exercised 0.94 scale on untargeted discs and 1.18 on active.
        expect(cancel.discRadius).toBeCloseTo(34 * 0.94, 0.5);
        expect(lock.discRadius).toBeCloseTo(34 * 1.18, 0.5);

        for (const item of geometry) {
          for (const ring of item.rings) {
            expect(ring.opaqueStartPx, `${dpr}x ${item.target} ${ring.sel} opaque stop in ${ring.mask}`).not.toBeNull();
            // Full halo opacity must start strictly inside the rendered disc rim (<= 31 px < 31.96 px at 0.94x).
            expect(ring.opaqueStartPx!, `${dpr}x ${item.target} ${ring.sel} must overlap under rim`).toBeLessThan(item.discRadius - 0.5);
            expect(Math.abs(ring.cx - item.discCx), `${dpr}x ${item.target} ${ring.sel} X centered`).toBeLessThanOrEqual(0.6);
            expect(Math.abs(ring.cy - item.discCy), `${dpr}x ${item.target} ${ring.sel} Y centered`).toBeLessThanOrEqual(0.6);
            expect(ring.radius, `${dpr}x ${item.target} ${ring.sel} extends outside disc`).toBeGreaterThan(item.discRadius);
          }
        }
      } finally {
        await context.close();
      }
    });
  }
});
