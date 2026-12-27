// The quoted words light up once where they stand (ui/design: chat/quote).
/** What stands on or beside the bubble. A face in a mention is drawn, also when it is a letter or an emoji. */
const NOT_THE_WORDS = '[data-message-quote], [data-message-marks], [data-message-beside], .bot-avatar';
const ONCE = { duration: 1800, easing: 'ease-out', fill: 'forwards' } as const;

/** Where `words` stand in what the bubble shows. Spaces do not count: a line break here is a space there. Nor does the
 *  `#` a chat's name is drawn with, or a `|`, which stands between two cells where the page has only an edge. */
function find(bubble: HTMLElement, words: string): Range | null {
  const want = words.replace(/[\s#|]+/g, '').replace(/…$/, '');
  const walker = document.createTreeWalker(bubble, NodeFilter.SHOW_TEXT, {
    acceptNode: (node) => (node.parentElement?.closest(NOT_THE_WORDS) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
  });
  const letters: { node: Text; at: number }[] = [];
  let text = '';
  for (let node = walker.nextNode() as Text | null; node; node = walker.nextNode() as Text | null) {
    for (let at = 0; at < node.data.length; at += 1) {
      if (/[\s#|]/.test(node.data[at])) continue;
      letters.push({ node, at });
      text += node.data[at];
    }
  }
  const from = want ? text.indexOf(want) : -1;
  if (from < 0) return null;
  const last = letters[from + want.length - 1];
  const range = document.createRange();
  range.setStart(letters[from].node, letters[from].at);
  range.setEnd(last.node, last.at + 1);
  return range;
}

export function lightUp(bubble: HTMLElement, words: string): boolean {
  const range = find(bubble, words);
  if (!range || typeof range.getClientRects !== 'function') return false;
  const home = bubble.getBoundingClientRect();
  if (getComputedStyle(bubble).position === 'static') bubble.style.position = 'relative';
  for (const box of Array.from(range.getClientRects())) {
    const light = document.createElement('span');
    light.dataset.lit = '';
    light.setAttribute('aria-hidden', 'true');
    light.className = 'pointer-events-none absolute rounded-sm bg-mint/40';
    // From the inner edge of the border, where an absolute child begins.
    light.style.left = `${box.left - home.left - bubble.clientLeft - 1}px`;
    light.style.top = `${box.top - home.top - bubble.clientTop - 1}px`;
    light.style.width = `${box.width + 2}px`;
    light.style.height = `${box.height + 2}px`;
    bubble.appendChild(light);
    const gone = () => light.remove();
    if (typeof light.animate !== 'function') gone();
    else light.animate([{ opacity: 0 }, { opacity: 1, offset: 0.12 }, { opacity: 1, offset: 0.75 }, { opacity: 0 }], ONCE).finished.then(gone, gone);
  }
  return true;
}
