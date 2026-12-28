// What this device draws of an emoji: the character in its own emoji font. On an iPhone and a Mac that is Apple's.
export const EMOJI_FONT = "'Apple Color Emoji', 'Noto Color Emoji', 'Twemoji Mozilla', 'Android Emoji', 'Segoe UI Emoji', 'Segoe UI Symbol', EmojiSymbols, sans-serif";

let pen: CanvasRenderingContext2D | null | undefined;
/** `null` where nothing can be measured (a test's page): then nothing is left out. */
export function emojiPen(): CanvasRenderingContext2D | null {
  if (pen !== undefined) return pen;
  try {
    pen = document.createElement('canvas').getContext('2d', { willReadFrequently: true });
  } catch {
    pen = null;
  }
  return pen;
}

const drawn = new Map<string, boolean>();
/** How much two pixels may differ and be the same: some browsers add a little noise to what a page reads. */
const NOISE = 8;
/** Whether `emoji` is drawn as one color glyph: a sequence the font lacks comes
 *  out as several glyphs (wider), and a missing glyph as nothing or as a monochrome
 *  fallback (it takes the fill color, which a color emoji ignores). */
export function systemDraws(emoji: string): boolean {
  const had = drawn.get(emoji);
  if (had !== undefined) return had;
  const context = emojiPen();
  if (!context) return true;
  const size = 8;
  context.canvas.width = size;
  context.canvas.height = size;
  context.font = `${size}px ${EMOJI_FONT}`;
  context.textBaseline = 'middle';
  let answer = context.measureText(emoji).width < size * 2;
  if (answer) {
    const pixels = (fill: string) => {
      context.clearRect(0, 0, size, size);
      context.fillStyle = fill;
      context.fillText(emoji, 0, size / 2);
      return context.getImageData(0, 0, size, size).data;
    };
    const blue = pixels('#00f');
    const red = pixels('#f00');
    answer = blue.some((value, index) => index % 4 === 3 && value > NOISE) && blue.every((value, index) => Math.abs(value - red[index]) <= NOISE);
  }
  drawn.set(emoji, answer);
  return answer;
}

/** An emoji is drawn at this size and scaled down, so that it stays sharp up to twice the size it stands at. From about
 *  24 px on the font's widths and heights are also in proportion, which below they are not. */
export const DRAWN = 36;
let fit: { size: number; shift: number } | null = null;
/** How to draw it so that its picture fills that size and stands in the middle: each font has its own width for it, and
 *  its own place on the line. Measured on one that is round and full. */
export function glyphFit(): { size: number; shift: number } {
  if (fit) return fit;
  fit = { size: DRAWN, shift: 0 };
  const context = emojiPen();
  if (!context || !systemDraws('🔴')) return fit;
  context.font = `${DRAWN}px ${EMOJI_FONT}`;
  context.textBaseline = 'alphabetic';
  const box = context.measureText('🔴');
  const [high, line] = [box.actualBoundingBoxAscent + box.actualBoundingBoxDescent, box.fontBoundingBoxAscent - box.fontBoundingBoxDescent];
  if (!(high > 0) || !Number.isFinite(line)) return fit;
  const less = Math.min(1, DRAWN / Math.max(high, box.actualBoundingBoxLeft + box.actualBoundingBoxRight));
  // An engine may count a pixel on each side of the picture: that is no wider font.
  const scale = less > 0.9 ? 1 : less;
  fit = { size: DRAWN * scale, shift: ((box.actualBoundingBoxAscent - box.actualBoundingBoxDescent - line) / 2) * scale };
  return fit;
}
