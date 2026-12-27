// The one set of emoji drawings (src/assets/noto): each stands still as a small picture and plays once when it is put
// somewhere. The player and the moving file come only when something plays, and never from outside.
import type { AnimationItem, LottiePlayer } from 'lottie-web';

import { canAnimate, prefersReducedMotion } from './motion';

const stills = import.meta.glob<string>('../assets/noto/*.webp', { eager: true, query: '?url&no-inline', import: 'default' });

/** The set names a drawing by its code points, some of them without the mark that asks for a picture. */
function find(files: Record<string, string>, emoji: string, type: string): string | undefined {
  const name = Array.from(emoji, (letter) => letter.codePointAt(0)!.toString(16)).join('_');
  return files[`../assets/noto/${name}.${type}`] ?? files[`../assets/noto/${name.replace(/_fe0f/g, '')}.${type}`];
}

export const stillOf = (emoji: string): string | undefined => find(stills, emoji, 'webp');

let player: Promise<LottiePlayer> | null = null;
const texts = new Map<string, Promise<string>>();

/** Tried again next time when it fails: the drawing stands there, only its motion is missing. */
function loadPlayer(): Promise<LottiePlayer> {
  player ??= import('lottie-web/build/player/lottie_light').then((module) => module.default);
  player.catch(() => { player = null; });
  return player;
}
function loadMoving(emoji: string): Promise<string> {
  const had = texts.get(emoji);
  if (had) return had;
  const text = import('./drawingFiles').then(async ({ moving }) => {
    const url = find(moving, emoji, 'json');
    const answer = url ? await fetch(url) : null;
    if (!answer?.ok) throw new Error('no such drawing');
    return answer.text();
  });
  texts.set(emoji, text);
  text.catch(() => texts.delete(emoji));
  return text;
}

/** The frame it stands on (0 when not named), and whether it opens on nothing and plays up to that one. */
type Moving = { stand?: number; opens?: boolean };
/** How much it grows while it plays: at this size its own motion is too small to be seen. */
const GROWN = 1.35;

/** Plays the drawing in `home` (a `Drawing`) once, from the frame it stands on back to it. `around` grows meanwhile. */
export async function playDrawing(home: HTMLElement, emoji: string, around?: HTMLElement | null): Promise<void> {
  if (!canAnimate(home) || prefersReducedMotion() || home.dataset.playing !== undefined) return;
  home.dataset.playing = '';
  let run: AnimationItem | null = null;
  const stage = document.createElement('span');
  stage.className = 'absolute inset-0';
  const picture = home.querySelector('img');
  const rest = () => {
    run?.destroy();
    stage.remove();
    picture?.style.removeProperty('visibility');
    delete home.dataset.playing;
  };
  try {
    const [lottie, text] = await Promise.all([loadPlayer(), loadMoving(emoji)]);
    if (!home.isConnected) return rest();
    const drawing = JSON.parse(text) as Moving;
    home.appendChild(stage);
    run = lottie.loadAnimation({ container: stage, renderer: 'svg', loop: false, autoplay: false, animationData: drawing });
    const { stand = 0, opens = false } = drawing;
    const start = () => {
      if (!run) return;
      picture?.style.setProperty('visibility', 'hidden');
      const all = run.totalFrames;
      const ms = ((opens ? stand : all) / (run.frameRate || 60)) * 1000;
      if (around && canAnimate(around)) {
        around.animate(
          [{ scale: '1' }, { scale: String(GROWN), offset: 0.1 }, { scale: String(GROWN), offset: 0.8 }, { scale: '1' }],
          { duration: Math.max(900, ms), easing: 'ease-in-out' },
        );
      }
      run.addEventListener('complete', rest);
      if (!stand) run.goToAndPlay(0, true);
      else run.playSegments(opens ? [0, stand] : [[stand, all], [0, stand]], true);
    };
    if (run.isLoaded) start();
    else run.addEventListener('DOMLoaded', start);
  } catch {
    rest();
  }
}
