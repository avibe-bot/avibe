// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';

/** A page whose canvas paints every glyph as `paint` says, for each fill it is given: red, green, blue, seen. */
async function on(paint: (fill: string) => number[], width = 8) {
  vi.resetModules();
  const context = {
    canvas: { width: 0, height: 0 }, font: '', textBaseline: '', fillStyle: '',
    measureText: () => ({ width }), clearRect: () => {}, fillText: () => {},
    getImageData: () => ({ data: new Uint8ClampedArray(Array.from({ length: 64 }, () => paint(context.fillStyle)).flat()) }),
  };
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(context as unknown as CanvasRenderingContext2D);
  return (await import('./systemEmoji')).systemDraws('🧭');
}

describe('whether the system draws an emoji', () => {
  afterEach(() => vi.restoreAllMocks());

  it('is yes for colours of its own, also where the browser blurs what a page reads', async () => {
    expect(await on(() => [220, 40, 40, 255])).toBe(true);
    expect(await on((fill) => [fill === '#f00' ? 221 : 220, 40, 40, 255])).toBe(true);
  });

  it('is no for nothing, for a glyph in the colour of the text, and for one that comes out as several', async () => {
    expect(await on(() => [0, 0, 0, 0])).toBe(false);
    expect(await on((fill) => (fill === '#f00' ? [255, 0, 0, 255] : [0, 0, 255, 255]))).toBe(false);
    expect(await on(() => [220, 40, 40, 255], 16)).toBe(false);
  });
});
