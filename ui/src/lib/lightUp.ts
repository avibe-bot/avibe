// The quoted words light up once where they stand (ui/design: chat/quote).
import { linesOf, spanOf, spanRead, wordsOf, type Line } from './letters';

const ONCE = { duration: 1800, easing: 'ease-out', fill: 'forwards' } as const;

/** The words light up once where they stand. */
export function lightLines(bubble: HTMLElement, lines: readonly Line[]) {
  if (getComputedStyle(bubble).position === 'static') bubble.style.position = 'relative';
  for (const line of lines) {
    const light = document.createElement('span');
    light.dataset.lit = '';
    light.setAttribute('aria-hidden', 'true');
    light.className = 'pointer-events-none absolute rounded-sm bg-mint/40';
    light.style.left = `${line.left - 1}px`;
    light.style.top = `${line.top - 1}px`;
    light.style.width = `${line.right - line.left + 2}px`;
    light.style.height = `${line.bottom - line.top + 2}px`;
    bubble.appendChild(light);
    const gone = () => light.remove();
    if (typeof light.animate !== 'function') gone();
    else light.animate([{ opacity: 0 }, { opacity: 1, offset: 0.12 }, { opacity: 1, offset: 0.75 }, { opacity: 0 }], ONCE).finished.then(gone, gone);
  }
}

/** `nth`: which of the places, where they stand there more than once. */
export function lightUp(bubble: HTMLElement, words: string, nth = 0): boolean {
  const written = nth ? wordsOf(bubble) : null;
  const meant = written && spanOf(written, { text: words, nth });
  if (meant) {
    lightLines(bubble, linesOf(bubble, written, meant));
    return true;
  }
  const all = wordsOf(bubble, 'read');
  const span = spanRead(all, words.replace(/…$/, ''));
  if (span) lightLines(bubble, linesOf(bubble, all, span));
  return Boolean(span);
}
