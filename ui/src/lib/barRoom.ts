/** What a bar keeps clear of the edges of the chat, of the bubble and of the words it is for. */
export const BAR_GAP = 8;

/** The highest and the lowest `top` of a bar that lies wholly in the part of the chat in view: under the title bar,
 *  over the input box and whatever stands on it. `chat` is the box the messages scroll in; in a browser on a phone the
 *  keyboard lies over the page, and only the visual viewport tells it. */
export function barRoom(chat: { top: number; bottom: number }, height: number, clock = 0): { highest: number; lowest: number } {
  const seen = window.visualViewport;
  const top = Math.max(chat.top, clock, seen?.offsetTop ?? 0);
  const bottom = Math.min(chat.bottom, seen ? seen.offsetTop + seen.height : window.innerHeight);
  // Where it only just fits, the gap gives way before the input box does.
  const highest = Math.max(top, Math.min(top + BAR_GAP, bottom - height));
  return { highest, lowest: Math.max(highest, bottom - height - BAR_GAP) };
}

/** The first of these places that has room; where none has, the end of the room away from `y`. */
export function barTop({ highest, lowest }: { highest: number; lowest: number }, height: number, places: number[], y: number): number {
  return places.find((top) => top >= highest && top <= lowest) ?? (y - highest > lowest + height - y ? highest : lowest);
}
