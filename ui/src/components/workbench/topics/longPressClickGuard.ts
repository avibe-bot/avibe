/**
 * Swallows a single synthetic `click` emitted right after a long-press lifts
 * onto a freshly opened bottom sheet (e.g. Chromium / Android / iPad touch-hold),
 * while disarming immediately on any new `pointerdown`, `touchstart`, or `keydown`
 * so the user's real next tap, mouse click, or keyboard activation never drops.
 */
export function armPostLongPressClickGuard(): () => void {
  if (typeof window === 'undefined') return () => undefined;

  let active = true;

  const disarm = () => {
    if (!active) return;
    active = false;
    window.removeEventListener('click', swallowClick, true);
    window.removeEventListener('pointerdown', disarm, true);
    window.removeEventListener('touchstart', disarm, true);
    window.removeEventListener('keydown', disarm, true);
  };

  const swallowClick = (event: MouseEvent) => {
    if (!active) return;
    event.preventDefault();
    event.stopPropagation();
    disarm();
  };

  window.addEventListener('click', swallowClick, true);
  window.addEventListener('pointerdown', disarm, true);
  window.addEventListener('touchstart', disarm, true);
  window.addEventListener('keydown', disarm, true);

  return disarm;
}
