/** What a bar keeps clear of the edges of the chat, of the bubble and of the words it is for. */
export const BAR_GAP = 8;

/** The highest and the lowest `top` of a bar that lies wholly in the part of the chat in view: under the title bar,
 *  over the input box and whatever stands on it. `chat` is the box the messages scroll in. */
export function barRoom(chat: { top: number; bottom: number }, height: number, clock = 0): { highest: number; lowest: number } {
  const highest = Math.max(chat.top, clock) + BAR_GAP;
  return { highest, lowest: Math.max(highest, Math.min(chat.bottom, window.innerHeight) - height - BAR_GAP) };
}
