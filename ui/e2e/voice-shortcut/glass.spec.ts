import { expect, test } from '../support/browserTest';

// Guards the VoiceArcOverlay frosted-glass contract on both Chromium and WebKit:
// 1. Structural (Chromium + WebKit): no ancestor between a target disc/halo and <body>
//    creates a WebKit Backdrop Root (`isolation: isolate`, `opacity < 1`, `filter`, or
//    `overflow: hidden|clip` on the fixed overlay), every disc/halo exposes a live blur
//    `backdrop-filter`, the halo is expanded (>= 120 px) with a radial fade mask, and each
//    disc background stays genuinely translucent rather than near-opaque.
// 2. Pixel proof (Chromium; Linux CI WPE WebKit skips `backdrop-filter` in headless
//    containers, while real Apple WebKit is proved via iOS Simulator captures): toggling
//    `backdrop-filter: none` measurably changes rendered pixels inside the Cancel disc and
//    halo over dense conversation text in both light and dark themes.
test.describe('VoiceArcOverlay frosted glass', () => {
  test.use({ viewport: { width: 390, height: 844 } });

  for (const theme of ['light', 'dark'] as const) {
    for (const phase of ['recording', 'locked', 'armed'] as const) {
      test(`keeps backdrop-filter free of Backdrop Roots (${theme}, ${phase})`, async ({ page }) => {
        await page.goto(`/e2e/voice-shortcut/fixture.html?surface=glass&theme=${theme}&phase=${phase}&lang=zh`);
        const cancelTarget = page.locator('[data-voice-target="cancel"]');
        await expect(cancelTarget).toBeVisible();
        await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));

        const audit = await page.evaluate(() => {
          const targets = Array.from(document.querySelectorAll<HTMLElement>('[data-voice-target]'));
          return targets.map((wrapper) => {
            const disc = wrapper.querySelector<HTMLElement>('.voice-target-disc');
            const halo = wrapper.querySelector<HTMLElement>('.voice-target-halo');
            const haloOuter = wrapper.querySelector<HTMLElement>('.voice-target-halo-outer');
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
            const haloStyle = halo ? getComputedStyle(halo) : null;
            const haloOuterRect = (haloOuter ?? halo)?.getBoundingClientRect() ?? null;
            return {
              target: wrapper.dataset.voiceTarget ?? '',
              ancestors,
              discBackdrop: discStyle ? (discStyle.backdropFilter || discStyle.getPropertyValue('-webkit-backdrop-filter')) : '',
              discBg: discStyle?.backgroundColor ?? '',
              haloBackdrop: haloStyle ? (haloStyle.backdropFilter || haloStyle.getPropertyValue('-webkit-backdrop-filter')) : '',
              haloMask: haloStyle ? (haloStyle.maskImage || haloStyle.getPropertyValue('-webkit-mask-image')) : '',
              haloWidth: haloOuterRect?.width ?? 0,
              haloHeight: haloOuterRect?.height ?? 0,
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
          expect(item.discBackdrop, `${item.target} disc backdrop-filter`).toContain('blur(');
          expect(item.haloBackdrop, `${item.target} halo backdrop-filter`).toContain('blur(');
          expect(item.haloMask, `${item.target} halo radial mask`).toContain('radial-gradient(');
          expect(item.haloWidth, `${item.target} halo width`).toBeGreaterThanOrEqual(120);
          expect(item.haloHeight, `${item.target} halo height`).toBeGreaterThanOrEqual(120);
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
      // Wait for the 300 ms snap-in animation to settle so both screenshots share identical geometry.
      await page.waitForTimeout(450);

      const box = await cancelTarget.boundingBox();
      expect(box).not.toBeNull();
      const clip = {
        x: Math.max(0, Math.floor(box!.x - 24)),
        y: Math.max(0, Math.floor(box!.y - 24)),
        width: Math.ceil(box!.width + 48),
        height: Math.ceil(box!.height + 48),
      };

      const withBlur = await page.screenshot({ clip, animations: 'disabled' });
      await page.addStyleTag({
        content: `
          .voice-target-disc, .voice-target-halo {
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
});
