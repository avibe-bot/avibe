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
/** Whether `emoji` is drawn as one color glyph: a sequence the font lacks comes
 *  out as several glyphs (wider), and a missing glyph as a monochrome fallback
 *  (it takes the fill color, which a color emoji ignores). */
export function systemDraws(emoji: string): boolean {
  const had = drawn.get(emoji);
  if (had !== undefined) return had;
  const context = emojiPen();
  if (!context) return true;
  const size = 2;
  context.canvas.width = size;
  context.canvas.height = size;
  context.font = `${size}px ${EMOJI_FONT}`;
  context.textBaseline = 'middle';
  let answer = context.measureText(emoji).width < size * 2;
  if (answer) {
    const pixels = (fill: string) => {
      context.clearRect(0, 0, size, size);
      context.fillStyle = fill;
      context.fillText(emoji, 0, 0);
      return context.getImageData(0, 0, size, size).data;
    };
    const blue = pixels('#00f');
    const red = pixels('#f00');
    for (let index = 0; answer && index < blue.length; index += 4) {
      answer = blue[index] === red[index] && blue[index + 1] === red[index + 1] && blue[index + 2] === red[index + 2];
    }
  }
  drawn.set(emoji, answer);
  return answer;
}

/** An emoji is drawn at this size and scaled down, so that it stays sharp up to twice the size it stands at. From about
 *  24 px on the font's widths and heights are also in proportion, which below they are not. */
export const DRAWN = 36;
let shift: number | null = null;
/** How far the picture stands above the middle of its line, which each font and engine has its own way about. */
export function glyphShift(): number {
  if (shift !== null) return shift;
  shift = 0;
  const context = emojiPen();
  if (!context) return shift;
  context.font = `${DRAWN}px ${EMOJI_FONT}`;
  context.textBaseline = 'alphabetic';
  const box = context.measureText('🔴');
  const [line, picture] = [box.fontBoundingBoxAscent - box.fontBoundingBoxDescent, box.actualBoundingBoxAscent - box.actualBoundingBoxDescent];
  if (Number.isFinite(line) && Number.isFinite(picture)) shift = (picture - line) / 2;
  return shift;
}
