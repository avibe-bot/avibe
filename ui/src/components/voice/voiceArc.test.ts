import { describe, expect, it } from 'vitest';

import { hitVoiceArc, measureVoiceArc, type VoiceArcRect, type VoiceArcRoot } from './voiceArc';

const DESKTOP_ROOT: VoiceArcRoot = { left: 0, bottom: 900, width: 1440, height: 900 };
const DESKTOP_COMPOSER: VoiceArcRect = { left: 304, right: 1384, top: 824, bottom: 884, width: 1080, height: 60 };
const PHONE_ROOT: VoiceArcRoot = { left: 0, bottom: 844, width: 390, height: 844 };
const PHONE_COMPOSER: VoiceArcRect = { left: 16, right: 374, top: 768, bottom: 828, width: 358, height: 60 };

describe('measureVoiceArc press-X anchoring and clamping', () => {
  it('centres the cluster on the press X at the left third on desktop and keeps hit-testing aligned', () => {
    const leftThirdX = DESKTOP_COMPOSER.left + DESKTOP_COMPOSER.width / 3; // 664
    const geo = measureVoiceArc(DESKTOP_COMPOSER, DESKTOP_ROOT, { wide: true, anchorX: leftThirdX })!;

    expect(geo.px).toBeCloseTo(leftThirdX, 4);
    expect(geo.t.cancel.x).toBeCloseTo(leftThirdX, 4);
    expect(geo.hint.x).toBeCloseTo(leftThirdX, 4);
    expect(geo.cardL + geo.cardW / 2).toBeCloseTo(leftThirdX, 4);
    expect(geo.cardL).toBeGreaterThanOrEqual(DESKTOP_COMPOSER.left);
    expect(geo.cardL + geo.cardW).toBeLessThanOrEqual(DESKTOP_COMPOSER.right);

    // Hit-testing each rendered disc follows the anchored origin.
    const lockY = geo.rootBottom - geo.t.lock.b;
    const cancelY = geo.rootBottom - geo.t.cancel.b;
    const editY = geo.rootBottom - geo.t.edit.b;
    expect(hitVoiceArc(geo.t.lock.x, lockY, 'home', 'mouse', geo)).toBe('lock');
    expect(hitVoiceArc(geo.t.cancel.x, cancelY, 'home', 'mouse', geo)).toBe('cancel');
    expect(hitVoiceArc(geo.t.edit.x, editY, 'home', 'mouse', geo)).toBe('edit');
    // The old composer midpoint (844) at cancel height is NOT over Cancel now.
    expect(hitVoiceArc(844, cancelY, 'home', 'mouse', geo)).not.toBe('cancel');
  });

  it('clamps discs (including 10px halo) and preview card inside the composer column and viewport at both edges', () => {
    const farLeft = measureVoiceArc(DESKTOP_COMPOSER, DESKTOP_ROOT, { wide: true, anchorX: DESKTOP_COMPOSER.left + 8 })!;
    expect(farLeft.t.lock.x - 44).toBeGreaterThanOrEqual(DESKTOP_COMPOSER.left - 0.01);
    expect(farLeft.cardL).toBeGreaterThanOrEqual(DESKTOP_COMPOSER.left);
    expect(farLeft.cardL).toBeGreaterThanOrEqual(20);

    const farRight = measureVoiceArc(DESKTOP_COMPOSER, DESKTOP_ROOT, { wide: true, anchorX: DESKTOP_COMPOSER.right - 8 })!;
    expect(farRight.t.edit.x + 44).toBeLessThanOrEqual(DESKTOP_COMPOSER.right + 0.01);
    expect(farRight.cardL + farRight.cardW).toBeLessThanOrEqual(DESKTOP_COMPOSER.right);
    expect(farRight.cardL + farRight.cardW).toBeLessThanOrEqual(DESKTOP_ROOT.width - 20);
  });

  it('shrinks and clamps the preview card within a narrow desktop composer column without crossing into the sidebar', () => {
    const narrowDesktop: VoiceArcRoot = { left: 0, bottom: 900, width: 800, height: 900 };
    const narrowComposer: VoiceArcRect = { left: 280, right: 768, top: 824, bottom: 884, width: 488, height: 60 };
    const geo = measureVoiceArc(narrowComposer, narrowDesktop, { wide: true, anchorX: 300 })!;

    expect(geo.t.lock.x - 44).toBeGreaterThanOrEqual(narrowComposer.left - 0.01);
    expect(geo.t.edit.x + 44).toBeLessThanOrEqual(narrowComposer.right + 0.01);
    expect(geo.cardW).toBeLessThanOrEqual(narrowComposer.width);
    expect(geo.cardL).toBeGreaterThanOrEqual(narrowComposer.left);
    expect(geo.cardL + geo.cardW).toBeLessThanOrEqual(narrowComposer.right);
  });

  it('follows press X on wide touch viewports too (decided by breakpoint, not pointer type)', () => {
    const tabletRoot: VoiceArcRoot = { left: 0, bottom: 768, width: 1024, height: 768 };
    const tabletComposer: VoiceArcRect = { left: 280, right: 992, top: 692, bottom: 752, width: 712, height: 60 };
    const pressX = tabletComposer.left + 200;
    const geo = measureVoiceArc(tabletComposer, tabletRoot, { wide: false, anchorX: pressX })!;

    expect(geo.px).toBeCloseTo(pressX, 4);
    expect(geo.t.cancel.x).toBeCloseTo(pressX, 4);
  });

  it('keeps the cluster centred on phone width even when anchorX is at the left third', () => {
    const expectedCenter = PHONE_COMPOSER.left + PHONE_COMPOSER.width / 2;
    const geo = measureVoiceArc(PHONE_COMPOSER, PHONE_ROOT, { wide: false, anchorX: PHONE_COMPOSER.left + 40 })!;

    expect(geo.px).toBeCloseTo(expectedCenter, 4);
    expect(geo.t.cancel.x).toBeCloseTo(expectedCenter, 4);
    expect(geo.hint.x).toBeCloseTo(expectedCenter, 4);
  });

  it('leaves avatar holds (no anchorX) centred on their anchor on desktop', () => {
    const avatar: VoiceArcRect = { left: 100, right: 154, top: 760, bottom: 814, width: 54, height: 54 };
    const geo = measureVoiceArc(avatar, DESKTOP_ROOT, { wide: true })!;
    const dx = geo.R * Math.sin((50 * Math.PI) / 180);

    expect(geo.px).toBeCloseTo(dx + 40, 4);
  });
});
