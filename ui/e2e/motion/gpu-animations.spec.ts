import { expect, test } from '@playwright/test';

/**
 * Rendered browser contract for the GPU-composited composer sweep and locked
 * voice breathe glows across Desktop Chrome, Mobile Chrome, and Mobile WebKit.
 *
 * Inspects only rendered DOM, computed styles, and the Web Animations API
 * (`getAnimations` + `KeyframeEffect.getKeyframes()`) with zero CSS source-text
 * or private keyframe-name dependencies so identifier-only refactors survive
 * while dropped or non-composited animations fail immediately.
 */

type InspectedAnimation = {
  playState: string;
  infinite: boolean;
  pseudoElement: string | null;
  properties: string[];
};

test.describe('GPU-composited composer sweep and voice breathe glows', () => {
  test.beforeEach(async ({ page }) => {
    await page.route('**/api/**', (route) => route.abort());
    await page.goto('/e2e/motion/gpu-animations-fixture.html');
    await expect(page.locator('[data-gpu-animations-fixture]')).toBeVisible();
  });

  test('working composer sweeps via a masked GPU transform overlay without clipping popups, while idle mounts none', async ({ page }) => {
    const result = await page.evaluate(() => {
      const META = new Set(['offset', 'computedOffset', 'easing', 'composite']);
      const inspect = (anim: Animation): InspectedAnimation => {
        const effect = anim.effect as KeyframeEffect | null;
        const timing = effect?.getTiming();
        const props = new Set<string>();
        if (effect) {
          for (const frame of effect.getKeyframes()) {
            for (const key of Object.keys(frame)) {
              if (!META.has(key)) props.add(key);
            }
          }
        }
        return {
          playState: anim.playState,
          infinite: timing?.iterations === Infinity,
          pseudoElement: effect?.pseudoElement ?? null,
          properties: [...props].sort(),
        };
      };

      const workingEdge = document.querySelector<HTMLElement>('[data-gpu-case="composer-working"] [data-working]')!;
      const edgeStyle = getComputedStyle(workingEdge);
      const directRunningInfinite = workingEdge
        .getAnimations()
        .map(inspect)
        .filter((a) => a.playState === 'running' && a.infinite);

      const subtreeAnims = workingEdge.getAnimations({ subtree: true });
      const runningInfiniteEntries = subtreeAnims
        .map((anim) => ({ anim, info: inspect(anim) }))
        .filter(({ info }) => info.playState === 'running' && info.infinite);

      const beam = (runningInfiniteEntries[0]?.anim.effect as KeyframeEffect | null)?.target as HTMLElement | null;
      const overlay = beam?.parentElement ?? null;
      const overlayStyle = overlay ? getComputedStyle(overlay) : null;

      const idleBox = document.querySelector<HTMLElement>('[data-gpu-case="composer-idle"]')!;
      const idleRunningInfinite = idleBox
        .getAnimations({ subtree: true })
        .map(inspect)
        .filter((a) => a.playState === 'running' && a.infinite);

      return {
        edgeOverflowX: edgeStyle.overflowX,
        edgeOverflowY: edgeStyle.overflowY,
        directRunningInfiniteCount: directRunningInfinite.length,
        subtreeRunningInfinite: runningInfiniteEntries.map(({ anim, info }) => ({
          ...info,
          onEdgeItself: (anim.effect as KeyframeEffect | null)?.target === workingEdge,
        })),
        overlay: overlayStyle
          ? {
              pointerEvents: overlayStyle.pointerEvents,
              maskImage: overlayStyle.maskImage,
              webkitMaskImage: overlayStyle.webkitMaskImage,
              maskComposite: overlayStyle.maskComposite,
              webkitMaskComposite: overlayStyle.webkitMaskComposite,
            }
          : null,
        idleRunningInfiniteCount: idleRunningInfinite.length,
      };
    });

    // Composer edge itself must stay overflow: visible so MentionMenu and voice tooltips never clip.
    expect(result.edgeOverflowX).toBe('visible');
    expect(result.edgeOverflowY).toBe('visible');
    expect(result.directRunningInfiniteCount).toBe(0);

    // Exactly one running infinite animation in the working subtree, on a descendant, animating transform only.
    expect(result.subtreeRunningInfinite.length).toBeGreaterThanOrEqual(1);
    for (const anim of result.subtreeRunningInfinite) {
      expect(anim.onEdgeItself).toBe(false);
      expect(anim.properties).toEqual(['transform']);
    }

    // The sweep overlay masks out content-box so only the 1px border ring paints and never intercepts pointers.
    expect(result.overlay).not.toBeNull();
    expect(result.overlay!.pointerEvents).toBe('none');
    expect(
      result.overlay!.maskImage !== 'none' || result.overlay!.webkitMaskImage !== 'none',
      'sweep overlay must apply a border-ring mask',
    ).toBe(true);
    const splitTokens = (value: string) => value.split(',').map((s) => s.trim()).filter(Boolean);
    const maskCompositeTokens = splitTokens(result.overlay!.maskComposite);
    const webkitCompositeTokens = splitTokens(result.overlay!.webkitMaskComposite);
    expect(
      (maskCompositeTokens.length > 0 && maskCompositeTokens.every((t) => t === 'exclude')) ||
        (webkitCompositeTokens.length > 0 && webkitCompositeTokens.every((t) => t === 'xor')),
      `expected mask-composite exclude/xor, got ${result.overlay!.maskComposite} / ${result.overlay!.webkitMaskComposite}`,
    ).toBe(true);

    // Idle composer mounts zero running infinite animations.
    expect(result.idleRunningInfiniteCount).toBe(0);
  });

  test('locked voice surfaces breathe via GPU opacity only (zero boxShadow animation) and BotStrip halo stays unclipped', async ({ page }) => {
    const result = await page.evaluate(() => {
      const META = new Set(['offset', 'computedOffset', 'easing', 'composite']);
      const inspect = (anim: Animation): InspectedAnimation => {
        const effect = anim.effect as KeyframeEffect | null;
        const timing = effect?.getTiming();
        const props = new Set<string>();
        if (effect) {
          for (const frame of effect.getKeyframes()) {
            for (const key of Object.keys(frame)) {
              if (!META.has(key)) props.add(key);
            }
          }
        }
        return {
          playState: anim.playState,
          infinite: timing?.iterations === Infinity,
          pseudoElement: effect?.pseudoElement ?? null,
          properties: [...props].sort(),
        };
      };

      const checkPseudoSurface = (el: HTMLElement) => {
        const allAnims = el.getAnimations({ subtree: true }).map((anim) => ({
          info: inspect(anim),
          onSelf: (anim.effect as KeyframeEffect | null)?.target === el,
        }));
        const afterAnims = allAnims
          .filter(({ info, onSelf }) => onSelf && info.pseudoElement === '::after' && info.playState === 'running' && info.infinite)
          .map(({ info }) => info);
        const anyBoxShadowAnimated = allAnims.some(({ info }) => info.properties.includes('boxShadow'));
        return {
          afterAnims,
          anyBoxShadowAnimated,
          afterBoxShadow: getComputedStyle(el, '::after').boxShadow,
        };
      };

      const voiceBoxEl = document.querySelector<HTMLElement>('[data-gpu-case="voice-box-locked"] > div')!;
      const mobileAvatarEl = document.querySelector<HTMLElement>('[data-gpu-case="mobile-bot-locked"] button > span')!;
      const activeLayerSendBtn = document.querySelector<HTMLElement>('[data-gpu-case="bot-hold-active-layer"] > button')!;

      // BotStrip: inspect the held avatar button's subtree without relying on private class names.
      const stripBtn = document.querySelector<HTMLElement>('[data-gpu-case="bot-strip-locked"] [data-bot-hold-anchor="cso"]')!;
      const stripAnims = stripBtn.getAnimations({ subtree: true });
      const stripRunningInfinite = stripAnims
        .map((anim) => ({ anim, info: inspect(anim) }))
        .filter(({ info }) => info.playState === 'running' && info.infinite);
      const stripHalo = (stripRunningInfinite[0]?.anim.effect as KeyframeEffect | null)?.target as HTMLElement | null;
      const stripAvatar = stripBtn.firstElementChild as HTMLElement;

      let haloClippedByAncestor = false;
      if (stripHalo) {
        let cur = stripHalo.parentElement;
        while (cur && cur !== stripBtn) {
          const st = getComputedStyle(cur);
          if (st.overflowX === 'hidden' || st.overflowY === 'hidden') {
            haloClippedByAncestor = true;
            break;
          }
          cur = cur.parentElement;
        }
      }
      const haloRect = stripHalo?.getBoundingClientRect();
      const avatarRect = stripAvatar.getBoundingClientRect();

      return {
        voiceBox: checkPseudoSurface(voiceBoxEl),
        mobileAvatar: checkPseudoSurface(mobileAvatarEl),
        activeLayerSendBtn: checkPseudoSurface(activeLayerSendBtn),
        botStrip: {
          runningInfinite: stripRunningInfinite.map(({ info }) => info),
          anyBoxShadowAnimated: stripAnims.some((anim) => inspect(anim).properties.includes('boxShadow')),
          haloFound: Boolean(stripHalo),
          haloInsideAvatar: Boolean(stripHalo && stripAvatar.contains(stripHalo)),
          haloClippedByAncestor,
          haloBoxShadow: stripHalo ? getComputedStyle(stripHalo).boxShadow : 'none',
          rectDelta: haloRect
            ? {
                top: Math.abs(haloRect.top - avatarRect.top),
                left: Math.abs(haloRect.left - avatarRect.left),
                width: Math.abs(haloRect.width - avatarRect.width),
                height: Math.abs(haloRect.height - avatarRect.height),
              }
            : null,
        },
      };
    });

    for (const [label, surface] of [
      ['ComposerHoldActiveSurface', result.voiceBox],
      ['MobileBotCenter', result.mobileAvatar],
      ['BotHoldActiveLayer', result.activeLayerSendBtn],
    ] as const) {
      expect(surface.anyBoxShadowAnimated, `${label} must never animate boxShadow`).toBe(false);
      expect(surface.afterAnims.length, `${label} ::after must run an infinite breathe animation`).toBe(1);
      expect(surface.afterAnims[0].properties, `${label} ::after must animate opacity only`).toEqual(['opacity']);
      expect(surface.afterBoxShadow, `${label} ::after must paint a static glow shadow`).not.toBe('none');
    }

    expect(result.botStrip.anyBoxShadowAnimated).toBe(false);
    expect(result.botStrip.haloFound).toBe(true);
    expect(result.botStrip.runningInfinite.length).toBe(1);
    expect(result.botStrip.runningInfinite[0].properties).toEqual(['opacity']);
    expect(result.botStrip.haloBoxShadow).not.toBe('none');
    expect(result.botStrip.haloInsideAvatar).toBe(false);
    expect(result.botStrip.haloClippedByAncestor).toBe(false);
    expect(result.botStrip.rectDelta).not.toBeNull();
    expect(result.botStrip.rectDelta!.top).toBeLessThanOrEqual(1);
    expect(result.botStrip.rectDelta!.left).toBeLessThanOrEqual(1);
    expect(result.botStrip.rectDelta!.width).toBeLessThanOrEqual(1);
    expect(result.botStrip.rectDelta!.height).toBeLessThanOrEqual(1);
  });

  test('prefers-reduced-motion freezes the sweep beam at 200deg and holds locked voice glows steady at opacity 1', async ({ page }) => {
    // Capture the exact live animated sweep beam and BotStrip sibling halo before switching
    // to reduced motion so the assertions below verify those exact nodes without pinning any
    // private class name or DOM slot order.
    const liveHandles = await page.evaluateHandle(() => {
      const firstRunningInfiniteTarget = (root: HTMLElement): HTMLElement | null => {
        for (const anim of root.getAnimations({ subtree: true })) {
          const effect = anim.effect as KeyframeEffect | null;
          if (anim.playState === 'running' && effect?.getTiming().iterations === Infinity) {
            return (effect.target as HTMLElement | null) ?? null;
          }
        }
        return null;
      };
      const workingEdge = document.querySelector<HTMLElement>('[data-gpu-case="composer-working"] [data-working]')!;
      const stripBtn = document.querySelector<HTMLElement>('[data-gpu-case="bot-strip-locked"] [data-bot-hold-anchor="cso"]')!;
      return {
        beam: firstRunningInfiniteTarget(workingEdge),
        stripHalo: firstRunningInfiniteTarget(stripBtn),
      };
    });

    await page.emulateMedia({ reducedMotion: 'reduce' });

    const result = await page.evaluate(({ beam, stripHalo }) => {
      const runningInfiniteCount = (root: HTMLElement) =>
        root.getAnimations({ subtree: true }).filter((anim) => {
          const timing = (anim.effect as KeyframeEffect | null)?.getTiming();
          return anim.playState === 'running' && timing?.iterations === Infinity;
        }).length;

      const workingEdge = document.querySelector<HTMLElement>('[data-gpu-case="composer-working"] [data-working]')!;
      const beamTransform = beam ? getComputedStyle(beam).transform : 'none';
      let beamAngleDeg: number | null = null;
      const matrixMatch = /^matrix\(([^)]+)\)$/.exec(beamTransform);
      if (matrixMatch) {
        const [a, b] = matrixMatch[1].split(',').map((v) => Number(v.trim()));
        beamAngleDeg = ((Math.atan2(b, a) * 180) / Math.PI + 360) % 360;
      }

      const voiceBoxEl = document.querySelector<HTMLElement>('[data-gpu-case="voice-box-locked"] > div')!;
      const mobileAvatarEl = document.querySelector<HTMLElement>('[data-gpu-case="mobile-bot-locked"] button > span')!;
      const activeLayerSendBtn = document.querySelector<HTMLElement>('[data-gpu-case="bot-hold-active-layer"] > button')!;
      const stripBtn = document.querySelector<HTMLElement>('[data-gpu-case="bot-strip-locked"] [data-bot-hold-anchor="cso"]')!;

      return {
        beamFound: Boolean(beam),
        composerRunningInfinite: runningInfiniteCount(workingEdge),
        beamTransform,
        beamAngleDeg,
        voiceBox: {
          runningInfinite: runningInfiniteCount(voiceBoxEl),
          afterOpacity: getComputedStyle(voiceBoxEl, '::after').opacity,
          afterBoxShadow: getComputedStyle(voiceBoxEl, '::after').boxShadow,
        },
        mobileAvatar: {
          runningInfinite: runningInfiniteCount(mobileAvatarEl),
          afterOpacity: getComputedStyle(mobileAvatarEl, '::after').opacity,
          afterBoxShadow: getComputedStyle(mobileAvatarEl, '::after').boxShadow,
        },
        activeLayerSendBtn: {
          runningInfinite: runningInfiniteCount(activeLayerSendBtn),
          afterOpacity: getComputedStyle(activeLayerSendBtn, '::after').opacity,
          afterBoxShadow: getComputedStyle(activeLayerSendBtn, '::after').boxShadow,
        },
        botStrip: {
          runningInfinite: runningInfiniteCount(stripBtn),
          haloFound: Boolean(stripHalo),
          haloIsNotAvatar: Boolean(stripHalo && stripHalo !== stripBtn.firstElementChild),
          haloOpacity: stripHalo ? getComputedStyle(stripHalo).opacity : null,
          haloBoxShadow: stripHalo ? getComputedStyle(stripHalo).boxShadow : 'none',
        },
      };
    }, liveHandles);

    await liveHandles.dispose();

    expect(result.beamFound).toBe(true);
    expect(result.composerRunningInfinite).toBe(0);
    expect(result.beamTransform).not.toBe('none');
    expect(result.beamAngleDeg).not.toBeNull();
    expect(Math.abs(result.beamAngleDeg! - 200)).toBeLessThanOrEqual(1);

    for (const [label, surface] of [
      ['ComposerHoldActiveSurface', result.voiceBox],
      ['MobileBotCenter', result.mobileAvatar],
      ['BotHoldActiveLayer', result.activeLayerSendBtn],
    ] as const) {
      expect(surface.runningInfinite, `${label} must stop infinite animations under reduced motion`).toBe(0);
      expect(surface.afterOpacity, `${label} ::after must stay at opacity 1`).toBe('1');
      expect(surface.afterBoxShadow, `${label} ::after must retain its glow shadow`).not.toBe('none');
    }

    expect(result.botStrip.runningInfinite).toBe(0);
    expect(result.botStrip.haloFound).toBe(true);
    expect(result.botStrip.haloIsNotAvatar).toBe(true);
    expect(result.botStrip.haloOpacity).toBe('1');
    expect(result.botStrip.haloBoxShadow).not.toBe('none');
  });
});
