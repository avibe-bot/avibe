import type { LetterFile } from '@/components/workbench/letters/lettersWire';

/** Points and bytes of all the pictures drawn at once. What is beyond is looked at one by one: one letter must not take
 *  the page down, nor load for minutes over a phone's connection before anybody asked. */
const AT_ONCE = { points: 100_000_000, bytes: 20 * 1024 * 1024 };

export function drawnAtOnce(files: LetterFile[]) {
  let { points, bytes } = AT_ONCE;
  return files.filter((file) => {
    if (!file.picture) return false;
    points -= file.picture.width * file.picture.height;
    bytes -= file.size;
    return points >= 0 && bytes >= 0;
  });
}
