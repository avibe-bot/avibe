import { expect, test } from '../support/browserTest';

/**
 * Browser geometry + CSS invariant proof for Switch, SwitchTrack, and ToggleSwitch
 * across Chromium and WebKit, light and dark themes, and fractional zoom levels.
 *
 * Guards two regressions:
 * 1. macOS WKWebView flexbox + aspect-ratio + border-box padding bug where an unsized
 *    stretched aspect-square thumb resolves against outer rail height and protrudes 2px
 *    out the bottom of the rail.
 * 2. Fractional-zoom vertical drift caused by transform compositor-layer promotion.
 */

type SwitchSample = {
  name: string;
  shared: boolean;
  railWidth: number;
  railHeight: number;
  thumbWidth: number;
  thumbHeight: number;
  topGap: number;
  bottomGap: number;
  leftGap: number;
  rightGap: number;
  alignItems: string;
  aspectRatio: string;
  flexShrink: string;
  transform: string;
};

test.describe('switch geometry across engines and zooms', () => {
  test.beforeEach(async ({ page }) => {
    await page.route('**/api/**', (route) => route.abort());
    await page.goto('/e2e/motion/switch-fixture.html');
    await expect(page.locator('[data-switch-fixture]')).toBeVisible();
  });

  for (const theme of ['light', 'dark'] as const) {
    for (const zoom of [1, 1.1, 1.25, 1.5] as const) {
      test(`keeps every switch thumb square, centred, and inside its rail (${theme}, zoom ${Math.round(zoom * 100)}%)`, async ({ page }) => {
        await page.evaluate(({ nextTheme, nextZoom }) => {
          document.documentElement.classList.toggle('dark', nextTheme === 'dark');
          document.documentElement.classList.toggle('light', nextTheme === 'light');
          document.documentElement.setAttribute('data-theme', nextTheme);
          (document.documentElement.style as unknown as Record<string, string>).zoom = String(nextZoom);
        }, { nextTheme: theme, nextZoom: zoom });

        const samples = await page.evaluate((): SwitchSample[] => {
          const read = (name: string, rail: Element, shared: boolean): SwitchSample => {
            const thumb = rail.firstElementChild as HTMLElement;
            const r = rail.getBoundingClientRect();
            const t = thumb.getBoundingClientRect();
            const railStyle = getComputedStyle(rail);
            const thumbStyle = getComputedStyle(thumb);
            return {
              name,
              shared,
              railWidth: r.width,
              railHeight: r.height,
              thumbWidth: t.width,
              thumbHeight: t.height,
              topGap: t.top - r.top,
              bottomGap: r.bottom - t.bottom,
              leftGap: t.left - r.left,
              rightGap: r.right - t.right,
              alignItems: railStyle.alignItems,
              aspectRatio: thumbStyle.aspectRatio,
              flexShrink: thumbStyle.flexShrink,
              transform: thumbStyle.transform,
            };
          };

          const out: SwitchSample[] = [];
          for (const id of ['menu-row-off', 'menu-row-on']) {
            const track = document.querySelector(`[data-switch-case="${id}"] span[aria-hidden="true"]`);
            if (track) out.push(read(id, track, true));
          }
          for (const wrapper of document.querySelectorAll('[data-switch-probe]')) {
            const name = wrapper.getAttribute('data-switch-probe')!;
            const shared = wrapper.hasAttribute('data-shared-switch');
            const rail = wrapper.firstElementChild;
            if (rail) out.push(read(name, rail, shared));
          }
          return out;
        });

        expect(samples.length).toBe(18);
        for (const s of samples) {
          expect(Math.abs(s.topGap - s.bottomGap), `${s.name} vertical centering`).toBeLessThanOrEqual(0.5);
          expect(Math.abs(s.thumbWidth - s.thumbHeight), `${s.name} square thumb`).toBeLessThanOrEqual(0.5);
          expect(s.topGap, `${s.name} top inside rail`).toBeGreaterThanOrEqual(-0.5);
          expect(s.bottomGap, `${s.name} bottom inside rail`).toBeGreaterThanOrEqual(-0.5);
          expect(s.leftGap, `${s.name} left inside rail`).toBeGreaterThanOrEqual(-0.5);
          expect(s.rightGap, `${s.name} right inside rail`).toBeGreaterThanOrEqual(-0.5);

          if (s.name.endsWith('-off')) {
            expect(s.leftGap, `${s.name} OFF thumb sits at left`).toBeLessThan(s.rightGap);
          } else {
            expect(s.rightGap, `${s.name} ON thumb sits at right`).toBeLessThan(s.leftGap);
          }

          if (s.shared) {
            expect(s.alignItems, `${s.name} rail uses items-center, never stretch`).toBe('center');
            expect(s.aspectRatio, `${s.name} thumb uses explicit size, never aspect-square`).toBe('auto');
            expect(s.flexShrink, `${s.name} thumb sets shrink-0`).toBe('0');
            expect(s.transform, `${s.name} thumb moves by margin, never transform`).toBe('none');
          }
        }
      });
    }
  }
});
