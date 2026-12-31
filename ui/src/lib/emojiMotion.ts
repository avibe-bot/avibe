// The motion of an emoji that is put on a message (ui/design: chat/reactions). The drawing is the device's own; what
// moves it is ours: the glyph as a whole, and here and there a few small things around it. It plays once, about twice as
// large as it stands, and is still. One table says which emoji has which motion; what it does not name bounces once.
//
// The hand of it: small, with weight, no rubber. Only `transform` and `opacity`, so the compositor carries it.
import { canAnimate, prefersReducedMotion } from './motion';
import { isApplePlatform } from './platform';
import { DRAWN } from './systemEmoji';

/** `x`, `y` in the size it plays at; `r`, `k` in degrees; `s` against the size it stands at; `o` how much is seen. */
type Pose = { x?: number; y?: number; r?: number; k?: number; s: number; sx?: number; sy?: number; o?: number };
/** A small thing beside it: a shape of `w` by `h`, `ms` long from `from` on, `p` from 0 to 1. Sizes as in a pose. */
type Bit = {
  shape: 'round' | 'bar' | 'ring' | 'paper' | 'star' | 'wisp' | 'drop';
  ink: string; w: number; h: number; from: number; ms: number;
  at: (p: number) => { x: number; y: number; r?: number; sx?: number; sy?: number; o?: number };
};
type Motion = {
  ms: number;
  at: (t: number) => Pose;
  /** Where it turns, from its middle, in its own size. */
  pivot?: [number, number];
  /** When what it stands on feels it come down. */
  thud?: number;
  bits?: () => Bit[];
  /** Two halves along `cut` (the outline of the left one), which part and meet: `x` and `r` of the right one. The cut
   *  follows Apple's drawing, so on another system it plays in one piece. */
  halves?: { cut: string; pivot: [number, number]; at: (t: number) => { x: number; r: number } };
  /** The pupils of the eyes, in the size of the eyes. */
  pupils?: (t: number) => { x: number; y: number };
};
/** What stands there already sets off after this long. */
const SETS_OFF_MS = 130;

/** How much larger it plays than it stands: a little more than it had under the finger. */
const PLAYS = 1.5;
const TURN = 2 * Math.PI;
const clamp = (v: number) => Math.min(1, Math.max(0, v));
/** From 0 to 1 between two moments, soft at both ends. */
const soft = (t: number, from: number, to: number) => { const p = clamp((t - from) / (to - from)); return p * p * (3 - 2 * p); };
/** The same, gone at once and slow to arrive: a hand that puts something down. */
const put = (t: number, from: number, to: number) => 1 - (1 - clamp((t - from) / (to - from))) ** 3;
const wave = (t: number, period: number, phase = 0) => Math.sin((TURN * t) / period + phase);
/** There within `up`, stays, and goes back within `down`. */
const swell = (t: number, from: number, up: number, stay: number, down: number) => soft(t, from, from + up) * (1 - soft(t, from + up + stay, from + up + stay + down));
const pulse = (t: number, from: number, up: number, down: number) => swell(t, from, up, 0, down);
const settle = (t: number, from: number, to: number) => PLAYS + (1 - PLAYS) * soft(t, from, to);
/** Seen, then gone in the last part of its time. */
const fade = (p: number, from = 0.6) => 1 - soft(p, from, 1);

/** Short lines that run out from a point, each in its own direction. */
const rays = (angles: number[], { x, y, near, far, from, ms, ink, h = 0.17 }: { x: number; y: number; near: number; far: number; from: number; ms: number; ink: string; h?: number }): Bit[] => angles.map((angle) => {
  const [dx, dy] = [Math.cos((angle * Math.PI) / 180), Math.sin((angle * Math.PI) / 180)];
  return { shape: 'bar', ink, w: 0.055, h, from, ms, at: (p) => {
    const d = near + (far - near) * put(p, 0, 1);
    return { x: x + dx * d, y: y + dy * d, r: angle + 90, sy: 0.35 + 0.65 * pulse(p, 0, 0.35, 0.65), o: fade(p, 0.45) };
  } };
});

const PAPER = ['var(--emoji-mint)', 'var(--emoji-gold)', 'var(--emoji-coral)', 'var(--emoji-mint-pale)'];
/** Nine pieces out of the popper's mouth: thrown, slowed by the air, falling, gone. Never twice the same. */
const paper = (from: number): Bit[] => Array.from({ length: 9 }, (_, index) => {
  const angle = (-68 + (index / 8 - 0.5) * 100 + (Math.random() - 0.5) * 12) * (Math.PI / 180);
  const speed = 7.5 + Math.random() * 5.5;
  const [spin, tumble, turned, ms] = [(Math.random() - 0.5) * 900, 260 + Math.random() * 260, Math.random() * 180, 700 + Math.random() * 160];
  const long = index % 3 === 0;
  return { shape: 'paper', ink: PAPER[index % PAPER.length], w: long ? 0.093 : 0.13, h: long ? 0.24 : 0.167, from, ms, at: (p) => {
    const t = (p * ms) / 1000;
    const air = (1 - Math.exp(-4.6 * t)) / 4.6;
    return { x: 0.32 + Math.cos(angle) * speed * air, y: -0.32 + Math.sin(angle) * speed * air + 6.5 * t * t, r: turned + spin * t, sy: 0.25 + 0.75 * Math.abs(Math.cos((tumble * t * Math.PI) / 90)), o: p < 0.6 ? 1 : 1 - (p - 0.6) / 0.4 };
  } };
});

/** When it kicks, falls, hits: moments that more than one part of a motion keeps to. */
const [KICK, FALL, HIT, CLINK, CRACK, LIFT] = [110, 130, 205, 285, 120, 300];

const clink = (cut: string): Motion => ({
  ms: 980,
  at: (t) => ({ y: -0.06 * pulse(t, CLINK - 20, 60, 200), s: settle(t, 620, 980) }),
  halves: { cut, pivot: [0.24, 0.44], at: (t) => { const apart = soft(t, 0, 190) * (1 - clamp((t - 200) / (CLINK - 200)) ** 2); return { x: 0.09 * apart, r: 15 * apart }; } },
  bits: () => rays([-152, -112, -68, -28], { x: 0, y: -0.38, near: 0.12, far: 0.46, from: CLINK, ms: 340, ink: 'var(--emoji-gold)' }),
});

export const MOTIONS = {
  // --- shared by families -------------------------------------------------------------------------------------------
  /** Up with a push, back past the middle a little, still. */
  nod: { ms: 820, pivot: [0, 0.4], at: (t) => {
    const w = wave(t, 440) * (1 - soft(t, 0, 760)) ** 0.8;
    return { y: -w * (w > 0 ? 0.3 : 0.16), r: -w * 7, s: settle(t, 400, 820) };
  } },
  /** Swells twice, the second time less. */
  beat: { ms: 820, at: (t) => ({ s: settle(t, 470, 820) * (1 + 0.2 * pulse(t, 0, 90, 170) + 0.14 * pulse(t, 240, 90, 200)) }) },
  /** Leans back and shakes all over. */
  laugh: { ms: 900, pivot: [0, 0.42], at: (t) => {
    const lean = soft(t, 0, 110) * (1 - soft(t, 380, 760));
    return { y: -Math.abs(wave(t, 220)) * 0.085 * lean, r: -7 * lean + 3.2 * wave(t, 110) * lean, s: settle(t, 560, 900) };
  } },
  /** Draws back, kicks, and the paper flies. */
  burst: { ms: 860, pivot: [-0.3, 0.3], bits: () => paper(KICK), at: (t) => {
    const d = 0.06 * pulse(t, 0, 80, 40) - 0.17 * (t < KICK + 45 ? soft(t, KICK, KICK + 45) : 1 - put(t, KICK + 45, 480));
    return { x: d, y: -d, r: d * 46, s: settle(t, 500, 860) };
  } },
  /** Comes down and lies there. */
  land: { ms: 640, thud: FALL, at: (t) => {
    const fall = clamp(t / FALL) ** 2;
    return { y: -0.42 * (1 - fall), s: settle(t, 330, 640) * (1 + 0.16 * (1 - fall)) };
  } },
  /** Moves over to one side to look, stays a moment, comes back. */
  glance: { ms: 900, pivot: [0, 0.3], at: (t) => {
    const g = put(t, 0, 240) * (1 - soft(t, 440, 700));
    return { x: -0.27 * g, y: 0.03 * g, r: -5 * g, sx: 1 - 0.05 * g, s: settle(t, 560, 900) };
  } },
  /** Licks up from its foot, unevenly. */
  flicker: { ms: 880, pivot: [0, 0.46], at: (t) => {
    const e = 1 - soft(t, 360, 780);
    const h = (0.75 * wave(t, 210) + 0.25 * wave(t, 90, 1)) * e;
    return { k: (5 * wave(t, 270) + 2 * wave(t, 118, 2)) * e, sy: 1 + 0.1 * h, sx: 1 - 0.045 * h, o: 1 - 0.14 * Math.max(0, wave(t, 130, 2)) * e, s: settle(t, 540, 880) };
  } },
  /** Lowers itself slowly, stays down a moment, and comes up. */
  bow: { ms: 900, pivot: [0, 0.46], at: (t) => {
    const b = swell(t, 0, 290, 130, 320);
    return { y: 0.15 * b, r: -4 * b, sy: 1 - 0.1 * b, s: settle(t, 570, 900) };
  } },
  /** Everything else: one soft bounce. */
  bounce: { ms: 560, at: (t) => ({ y: -0.24 * Math.sin(Math.PI * clamp(t / 300)), s: settle(t, 210, 560) }) },

  // --- of their own -------------------------------------------------------------------------------------------------
  /** 👀 The pupils go once round and rest where they stand. */
  roll: { ms: 1100, at: (t) => ({ s: settle(t, 780, 1100) }), pupils: (t) => {
    const angle = TURN * (0.35 * soft(t, 90, 760) + 0.65 * clamp((t - 90) / 670));
    return { x: EYES.reach[0] * (Math.cos(angle) - 1), y: EYES.reach[1] * Math.sin(angle) };
  } },
  /** 🚀 Trembles, goes up and away, comes from below and is back. */
  launch: { ms: 1200, at: (t) => {
    const tremble = soft(t, 0, 140) * (1 - soft(t, LIFT + 60, LIFT + 160));
    const up = clamp((t - LIFT) / 290) ** 2.2;
    const back = t < 610 ? null : put(t, 610, 960);
    const d = back === null ? 2.3 * up : -1.5 * (1 - back);
    return {
      x: d * 0.71 + 0.02 * wave(t, 46) * tremble, y: -d * 0.71 + 0.02 * wave(t, 57, 1) * tremble, r: 1.4 * wave(t, 61) * tremble,
      o: back === null ? 1 - soft(up, 0.55, 1) : soft(t, 610, 720), s: settle(t, 880, 1200),
    };
  }, bits: () => [
    ...[90, 170, 250, 320].map((from, index): Bit => ({ shape: 'round', ink: index % 2 ? 'var(--emoji-coral)' : 'var(--emoji-gold)', w: 0.17, h: 0.17, from, ms: 240, at: (p) => (
      { x: -0.44 - 0.3 * p + 0.05 * (index % 2 ? 1 : -1) * p, y: 0.44 + 0.3 * p, sx: 1 - 0.7 * p, sy: 1 - 0.7 * p, o: fade(p, 0.4) }) })),
    ...[[-0.5, 0.16], [-0.12, 0.55], [-0.62, 0.42], [-0.34, 0.66], [-0.5, 0.52]].map(([x, y], index): Bit => ({ shape: 'round', ink: 'var(--emoji-smoke)', w: 0.34, h: 0.34, from: 200 + index * 45, ms: 520, at: (p) => (
      { x: -0.4 + (x + 0.15) * put(p, 0, 1), y: 0.4 + (y - 0.1) * put(p, 0, 1), sx: 0.35 + 0.75 * put(p, 0, 1), sy: 0.35 + 0.75 * put(p, 0, 1), o: 0.8 * soft(p, 0, 0.12) * (1 - soft(p, 0.25, 1)) }) })),
  ] },
  /** 👌 The fingers close, and the hand gives it a small beat. */
  pinch: { ms: 880, pivot: [-0.2, 0.05], at: (t) => {
    const [close, beat] = [pulse(t, 0, 120, 110), swell(t, 130, 110, 70, 240)];
    return { y: 0.05 * close - 0.17 * beat, r: 8 * close - 8 * beat, s: settle(t, 520, 880) * (1 - 0.14 * close + 0.1 * beat) };
  }, bits: () => rays([-205, -160, -115], { x: -0.2, y: -0.12, near: 0.36, far: 0.66, from: 165, ms: 320, ink: 'var(--emoji-gold)' }) },
  /** ✅ Lifted, brought down like a stamp, and one ring runs out from it. */
  stamp: { ms: 860, thud: HIT, at: (t) => {
    const up = soft(t, 0, 105);
    const left = 1 - clamp((t - 110) / (HIT - 110)) ** 2.4;
    return { y: -(0.34 + 0.2 * up) * left, r: -8 * up * left, s: settle(t, 500, 860) * (1 + (0.16 + 0.14 * up) * left) * (1 - 0.05 * pulse(t, HIT, 30, 130)) };
  }, bits: () => [{ shape: 'ring', ink: 'var(--emoji-mint)', w: 2.1, h: 2.1, from: HIT, ms: 440, at: (p) => ({ x: 0, y: 0, sx: 0.46 + 0.54 * put(p, 0, 1), sy: 0.46 + 0.54 * put(p, 0, 1), o: 0.9 * (1 - soft(p, 0.2, 1)) }) }] },
  /** 💪 Swells, and once more with all it has. */
  flex: { ms: 1040, pivot: [-0.05, 0.42], at: (t) => {
    const [one, two] = [swell(t, 0, 140, 60, 140), swell(t, 370, 170, 170, 170)];
    return { y: -0.02 * one - 0.05 * two, r: -4 * one - 7 * two + 1.1 * wave(t, 54) * two * two, s: settle(t, 720, 1040) * (1 + 0.12 * one + 0.24 * two) };
  } },
  /** 👋 Waves from the wrist. */
  wave: { ms: 1120, pivot: [0.2, 0.42], at: (t) => ({ r: 17 * wave(t, 310) * soft(t, 0, 60) * (1 - soft(t, 480, 940)), s: settle(t, 780, 1120) }) },
  /** 🥂 🍻 The two are drawn apart, meet, and it sparks. Glasses stand side by side, one mug stands before the other. */
  clink: clink('-20% -20%, 50% -20%, 50% 120%, -20% 120%'),
  cheers: clink('-20% -20%, 42% -20%, 42% 27%, 50% 27.5%, 58% 33%, 60% 40%, 57% 48%, 52% 70%, 49% 92%, 49% 120%, -20% 120%'),
  /** 💯 And a line under it, and one more. */
  underline: { ms: 1060, pivot: [0, 0.3], at: (t) => ({ y: -0.06 * pulse(t, 0, 130, 240), r: -5 * swell(t, 0, 130, 160, 260), s: settle(t, 700, 1060) * (1 + 0.08 * pulse(t, 0, 130, 240)) }),
    bits: () => ([[0.95, 0.63, 150, 0], [0.62, 0.77, 330, 0.06]] as const).map(([w, y, from, x]): Bit => ({ shape: 'bar', ink: 'var(--emoji-red)', w, h: 0.075, from, ms: 860 - from, at: (p) => {
      const drawn = put(p * (860 - from), 0, 190);
      return { x: x - (w / 2) * (1 - drawn), y: y + 0.03 * (1 - drawn), r: -5, sx: drawn, o: fade(p, 0.72) };
    } })) },
  /** 💔 A jolt, it comes apart, sinks a little, and is mended as far as it can be. */
  crack: { ms: 1100, at: (t) => ({ x: 0.05 * wave(t, 62) * (1 - soft(t, 90, 260)), y: 0.09 * swell(t, 180, 260, 160, 280), s: settle(t, 760, 1100) }),
    halves: { cut: '-20% -20%, 50% -20%, 49.5% 22%, 40% 36.5%, 52% 50.5%, 39.5% 66.5%, 49% 92%, 49% 120%, -20% 120%', pivot: [0, 0.44], at: (t) => {
      const apart = put(t, CRACK, CRACK + 110) * (1 - soft(t, 540, 820));
      return { x: 0.045 * apart, r: 10 * apart };
    } },
    bits: () => [-1, 1].map((side): Bit => ({ shape: 'paper', ink: 'var(--emoji-red)', w: 0.09, h: 0.11, from: CRACK + 10, ms: 520, at: (p) => ({ x: side * 0.34 * p - 0.03, y: -0.25 - 0.55 * p + 1.75 * p * p, r: side * 200 * p, o: fade(p, 0.5) }) })) },
  /** ☕ Set down, and it steams. */
  steam: { ms: 1180, thud: 230, at: (t) => ({ y: -0.13 * Math.sin(Math.PI * clamp(t / 230)), s: settle(t, 800, 1180) }),
    bits: () => [[-0.2, 90], [0.02, 250], [-0.1, 430]].map(([x, from]): Bit => ({ shape: 'wisp', ink: 'var(--emoji-steam)', w: 0.2, h: 0.5, from, ms: 640, at: (p) => (
      { x: x + 0.04 * Math.sin(p * 5), y: -0.52 - 0.5 * p, sx: 0.8 + 0.35 * p, sy: 0.55 + 0.6 * put(p, 0, 1), o: 0.85 * soft(p, 0, 0.25) * (1 - soft(p, 0.4, 1)) }) })) },
  /** 🤝 Up and down, as hands are shaken. */
  shake: { ms: 900, at: (t) => { const w = wave(t, 250) * (1 - soft(t, 360, 720)); return { y: -0.16 * w, r: -2.5 * w, s: settle(t, 560, 900) }; } },
  /** 😭 Sobs, and the tears fly. */
  sob: { ms: 1100, pivot: [0, 0.42], at: (t) => { const e = soft(t, 0, 90) * (1 - soft(t, 560, 860)); return { y: 0.045 * wave(t, 170) * e, r: 2 * wave(t, 340) * e, s: settle(t, 760, 1100) }; },
    bits: () => [90, 200, 310, 420, 530].map((from, index): Bit => { const side = index % 2 ? 1 : -1; return { shape: 'drop', ink: 'var(--emoji-tear)', w: 0.13, h: 0.13, from, ms: 460, at: (p) => (
      { x: side * (0.4 + 0.5 * p), y: -0.05 - 0.75 * p + 1.65 * p * p, r: side * (-60 + 130 * p) + 45, o: soft(p, 0, 0.1) * fade(p) }) }; }) },
  /** 🔔 Swings from where it hangs. */
  ring: { ms: 1060, pivot: [0, -0.46], at: (t) => ({ r: 20 * wave(t, 270) * soft(t, 0, 50) * (1 - soft(t, 300, 900)), s: settle(t, 720, 1060) }) },
  /** ✨ Turns a little, and small ones light up around it. */
  twinkle: { ms: 980, at: (t) => ({ r: 9 * swell(t, 0, 200, 80, 320), s: settle(t, 620, 980) * (1 + 0.12 * pulse(t, 0, 200, 300)) }),
    bits: () => [[0.72, -0.42, 60, 0.34], [-0.68, 0.1, 210, 0.26], [0.5, 0.62, 340, 0.3], [-0.42, -0.66, 440, 0.22]].map(([x, y, from, w]): Bit => ({ shape: 'star', ink: 'var(--emoji-gold)', w, h: w, from, ms: 420, at: (p) => ({ x, y, r: 40 * p, sx: pulse(p, 0, 0.4, 0.6), sy: pulse(p, 0, 0.4, 0.6) }) })) },
  /** 💡 Flickers, and is on. */
  light: { ms: 980, at: (t) => ({ o: t < 40 ? 1 - 0.55 * soft(t, 0, 40) : t < 95 ? 0.45 + 0.4 * soft(t, 60, 95) : t < 210 ? 0.85 - 0.4 * soft(t, 110, 140) : 0.45 + 0.55 * soft(t, 210, 240), s: settle(t, 620, 980) * (1 + 0.1 * pulse(t, 210, 90, 240)) }),
    bits: () => rays([-180, -144, -108, -72, -36, 0], { x: 0, y: -0.12, near: 0.5, far: 0.8, from: 225, ms: 460, ink: 'var(--emoji-gold)', h: 0.2 }) },
} satisfies Record<string, Motion>;
export type MotionName = keyof typeof MOTIONS;
/** How long it takes the pupils of standing eyes to go round once. */
export const TURNS_MS = SETS_OFF_MS + MOTIONS.roll.ms;

/** Which emoji has which. The ones of their own first, then the families. */
const TABLE: Partial<Record<MotionName, string>> = {
  roll: '👀', launch: '🚀', pinch: '👌', stamp: '✅ ☑️ ✔️', flex: '💪', wave: '👋', clink: '🥂', cheers: '🍻', underline: '💯', crack: '💔', steam: '☕ 🍵',
  shake: '🤝', sob: '😭', ring: '🔔 🛎️', twinkle: '✨ ⭐ 🌟 💫', light: '💡',
  nod: '👍 👎 ✌️ 🤞 🤟 🤘 🤙 🤌 ✊ 👊 ✋ 🖖 👉 👈 ☝️ 👆 👇 🫡 🙂‍↕️ 😌 😎',
  beat: '❤️ 🧡 💛 💚 🩵 💙 💜 🤎 🖤 🩶 🤍 🩷 💖 💗 💓 💕 💞 💝 ❤️‍🩹 💋 😍 🥰 😘 😻 🤩 🥹 🫶 🫰 🤗 🫂 👏 🙌',
  laugh: '😂 🤣 😆 😅 😄 😁 😹 🤭 😜 🤪 😝 😛 🫨 😬 🥶 😱 😨 🤯 😤 😡 🤬 👻 ⏰ 📣 📢',
  burst: '🎉 🎊 🥳 🍾 🎁 🎂 🏆 🎈 🎆 🎇',
  land: '❌ ❗ ❓ ‼️ ⁉️ ⚠️ 🛑 ⛔ 🚫 🚨 🚧 ➕ 🏁 🚩 🆕 🆗 🔒 📦 📌',
  glance: '🧐 🤔 🤨 🙄 😏 🫣 🤫 😒 🙂‍↔️ 🔎 🔍 🙈',
  flicker: '🔥 ❤️‍🔥 ⚡ 💥 💣 🕯️',
  bow: '🙏 🤲 🙇 😔 😞 😢 🥺 😓 🥲 ☹️ 🙁 😿',
};
const bare = (emoji: string) => emoji.replace(/\ufe0f/g, '');
const named = new Map(Object.entries(TABLE).flatMap(([name, all]) => all.split(' ').map((emoji) => [bare(emoji), name as MotionName] as const)));
export const motionOf = (emoji: string): MotionName => named.get(bare(emoji)) ?? 'bounce';

/** The eyes are the one drawing of our own, for a glyph's pupils cannot turn. Where they rest, and how far they go. */
export const EYES = { rest: [0.052, 0.045], reach: [0.054, 0.145] } as const;

// --- from numbers to frames -----------------------------------------------------------------------------------------
const STEP = 1000 / 60;
const n = (v: number) => Number(v.toFixed(4));
const pair = ([x, y]: readonly [number, number], unit: number) => `${n(x * unit)}px, ${n(y * unit)}px`;
/** Every frame of `ms`, evenly. Each names the same functions in the same order, so that every part is carried over on its own. */
const frames = (ms: number, frame: (t: number) => Keyframe): Keyframe[] => {
  const count = Math.max(1, Math.round(ms / STEP));
  return Array.from({ length: count + 1 }, (_, index) => ({ ...frame((index / count) * ms), offset: index / count }));
};
function drawn({ x = 0, y = 0, r = 0, k = 0, s, sx = 1, sy = 1 }: Pose, size: number, [px, py]: [number, number] = [0, 0]): string {
  return `translate(${pair([x, y], size * PLAYS)}) scale(${n((s * size) / DRAWN)}) translate(${pair([px, py], DRAWN)}) `
    + `rotate(${n(r)}deg) skewX(${n(k)}deg) scale(${n(sx)}, ${n(sy)}) translate(${pair([-px, -py], DRAWN)})`;
}

// --- over the page --------------------------------------------------------------------------------------------------
/** What flies is over everything and in the way of nothing: no list cuts it off, and it makes none longer. It goes with
 *  the place it belongs to when that is scrolled. */
let sky: HTMLElement | null = null;
const flying = new Map<HTMLElement, { home: HTMLElement; x: number; y: number }>();
const middleOf = (el: Element) => { const box = el.getBoundingClientRect(); return { x: box.left + box.width / 2, y: box.top + box.height / 2 }; };
const follow = () => {
  for (const [holder, { home, x, y }] of flying) {
    if (!home.isConnected) { land(holder); continue; }
    const now = middleOf(home);
    holder.style.translate = `${now.x - x}px ${now.y - y}px`;
  }
};
function rise(home: HTMLElement, at: { x: number; y: number }): HTMLElement {
  if (!sky) {
    sky = document.createElement('div');
    sky.dataset.emojiSky = '';
    sky.setAttribute('aria-hidden', 'true');
    sky.className = 'pointer-events-none fixed inset-0 z-[70] overflow-hidden';
    document.body.append(sky);
    window.addEventListener('scroll', follow, { capture: true, passive: true });
  }
  const holder = document.createElement('span');
  holder.style.cssText = `position:absolute;left:${at.x}px;top:${at.y}px`;
  sky.append(holder);
  flying.set(holder, { home, ...middleOf(home) });
  return holder;
}
function land(holder: HTMLElement): void {
  holder.remove();
  flying.delete(holder);
  if (flying.size || !sky) return;
  window.removeEventListener('scroll', follow, { capture: true });
  sky.remove();
  sky = null;
}
/** The same drawing once more, its middle on the holder's place. */
function copyInto(holder: HTMLElement, glyph: HTMLElement): HTMLElement {
  const copy = glyph.cloneNode(true) as HTMLElement;
  copy.style.left = copy.style.top = '0';
  holder.append(copy);
  return copy;
}

const SHAPES: Record<Bit['shape'], (ink: string) => string> = {
  round: (ink) => `border-radius:50%;background:${ink}`,
  bar: (ink) => `border-radius:99px;background:${ink}`,
  paper: (ink) => `border-radius:0.75px;background:${ink}`,
  drop: (ink) => `border-radius:0 50% 50% 50%;background:${ink}`,
  ring: (ink) => `border-radius:50%;border:2px solid ${ink}`,
  star: (ink) => `background:${ink};clip-path:polygon(50% 0,60% 40%,100% 50%,60% 60%,50% 100%,40% 60%,0 50%,40% 40%)`,
  wisp: () => '',
};
const WISP = '<svg viewBox="0 0 8 20" width="100%" height="100%" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"><path d="M4 19C1 15.5 1.4 12.6 4 10S7 4.600 4 1"/></svg>';
function throwBit(holder: HTMLElement, bit: Bit, unit: number, delay: number): Promise<unknown> {
  const el = document.createElement('span');
  const [w, h] = [bit.w * unit, bit.h * unit];
  el.style.cssText = `position:absolute;box-sizing:border-box;opacity:0;left:${n(-w / 2)}px;top:${n(-h / 2)}px;width:${n(w)}px;height:${n(h)}px;color:${bit.ink};${SHAPES[bit.shape](bit.ink)}`;
  if (bit.shape === 'wisp') el.innerHTML = WISP;
  holder.append(el);
  return el.animate(frames(bit.ms, (t) => {
    const { x, y, r = 0, sx = 1, sy = 1, o = 1 } = bit.at(t / bit.ms);
    return { transform: `translate(${pair([x, y], unit)}) rotate(${n(r)}deg) scale(${n(sx)}, ${n(sy)})`, opacity: n(o) };
  }), { duration: bit.ms, delay: delay + bit.from }).finished;
}

// --- the way from the finger to its place ---------------------------------------------------------------------------
let tapped: { emoji: string; x: number; y: number; size: number; at: number } | null = null;
/** `drawing` was tapped in a menu that is gone in the same moment: the emoji leaves from there. */
export function leavesFrom(button: Element, emoji: string): void {
  const drawing = button.querySelector('[data-drawing]');
  if (drawing) tapped = { emoji: bare(emoji), ...middleOf(drawing), size: drawing.getBoundingClientRect().width, at: performance.now() };
}
/** Off softly, a slight arc, and slower towards the place. Answers how long it takes. */
function fly(home: HTMLElement, glyph: HTMLElement, start: { x: number; y: number; size: number }, size: number, first: Pose, running: Set<HTMLElement>): number {
  const to = middleOf(home);
  const [dx, dy] = [start.x - to.x, start.y - to.y];
  const far = Math.hypot(dx, dy);
  const ms = Math.round(Math.min(440, 240 + far * 0.42));
  const arc = Math.min(26, far * 0.16);
  const [goalX, goalY] = [(first.x ?? 0) * size * PLAYS, (first.y ?? 0) * size * PLAYS];
  const holder = rise(home, to);
  running.add(holder);
  const run = copyInto(holder, glyph).animate(frames(ms, (t) => {
    const p = soft(t, 0, ms) * 0.55 + put(t, 0, ms) * 0.45;
    const [x, y] = [dx + (goalX - dx) * p, dy + (goalY - dy) * p - arc * Math.sin(Math.PI * p)];
    return { transform: `translate(${n(x)}px, ${n(y)}px) scale(${n((start.size + (first.s * size - start.size) * p) / DRAWN)})` };
  }), { duration: ms, fill: 'forwards' });
  void run.finished.then(() => land(holder), () => land(holder));
  return ms;
}

// --- playing --------------------------------------------------------------------------------------------------------
const playing = new WeakMap<HTMLElement, () => void>();
/** It stands still at once, and what flew for it is gone. */
export const stopEmoji = (home: HTMLElement): void => playing.get(home)?.();

/** When the pupils in a `Drawing` last began to go round, by the clock of the page. */
const wentRound = new WeakMap<HTMLElement, number>();
function goRound(home: HTMLElement, at: number): Animation | undefined {
  const { ms, pupils } = MOTIONS.roll;
  return home.querySelector('[data-pupils]')?.animate(
    frames(ms, (t) => { const { x, y } = pupils(t); return { transform: `translate(${pair([x, y], DRAWN)})` }; }),
    { duration: ms, delay: at - performance.now() },
  );
}
/** `copy` is on its way with what stood in `home`: a turn the pupils were in the middle of is finished there. */
export function turnsOnAs(copy: HTMLElement, home: HTMLElement): void {
  const at = wentRound.get(home);
  if (at !== undefined && performance.now() < at + MOTIONS.roll.ms) goRound(copy, at);
}

/** It just comes, and is at rest. */
const COMES: Motion = { ms: 60, at: () => ({ s: 1 }) };

/** Brings the emoji into `home` (a `Drawing`) and plays its motion once: from under the finger when it was tapped in a
 *  menu just now, else it comes where it stands. `on`: what it stands on, which appears under it when it is `fresh`.
 *  `only`: it `comes` and is at rest, or it stands there already and `moves`. */
export function playEmoji(home: HTMLElement, emoji: string, { on, fresh = false, wait = 0, only }: { on?: HTMLElement | null; fresh?: boolean; wait?: number; only?: 'comes' | 'moves' } = {}): void {
  const start = tapped && tapped.emoji === bare(emoji) && performance.now() - tapped.at < 500 ? tapped : null;
  if (start) tapped = null;
  stopEmoji(home);
  wentRound.delete(home);
  const glyph = home.querySelector<HTMLElement>('[data-glyph]');
  const size = home.offsetWidth;
  // Nor where nobody looks: in another tab, or in a chat that something else covers.
  if (!glyph || !size || document.hidden || !canAnimate(glyph) || prefersReducedMotion()) return;
  const unit = size * PLAYS;
  const motion: Motion = only === 'comes' ? COMES : MOTIONS[motionOf(emoji)];
  const first = motion.at(0);
  const before = only === 'moves' ? { s: 1 } : { ...first, s: first.s * 0.6 };
  const flown = new Set<HTMLElement>();
  const runs: Animation[] = [];
  const undo: (() => void)[] = [];
  const stop = () => {
    playing.delete(home);
    for (const run of runs) run.cancel();
    for (const holder of flown) land(holder);
    for (const each of undo) each();
  };
  playing.set(home, stop);
  home.dataset.playing = '';
  undo.push(() => { delete home.dataset.playing; });
  // On words it has a thin edge, drawn by a filter; WebKit cuts what grows to the filter's box, so it goes without.
  const edged = home.closest<HTMLElement>('[data-word-mark]');
  if (edged?.style.filter) {
    const { filter } = edged.style;
    edged.style.filter = 'none';
    undo.push(() => { edged.style.filter = filter; });
  }

  let arrives = wait;
  if (start) {
    arrives = fly(home, glyph, start, size, first, flown);
    runs.push(home.animate([{ opacity: 0 }, { opacity: 0 }], { duration: arrives }));
  } else {
    runs.push(glyph.animate(
      [{ transform: drawn(before, size, motion.pivot), opacity: only === 'moves' ? 1 : 0 }, { transform: drawn(first, size, motion.pivot), opacity: first.o ?? 1 }],
      { duration: SETS_OFF_MS, delay: wait, easing: 'cubic-bezier(0.2, 0.7, 0.3, 1)', fill: 'backwards' },
    ));
    arrives = wait + SETS_OFF_MS;
  }
  const timing = { duration: motion.ms, delay: arrives, fill: 'backwards' as const };
  const main = glyph.animate(frames(motion.ms, (t) => { const pose = motion.at(t); return { transform: drawn(pose, size, motion.pivot), opacity: n(pose.o ?? 1) }; }), start ? timing : { ...timing, fill: 'none' });
  runs.push(main);

  const { halves, pupils, bits, thud } = motion;
  if (halves && isApplePlatform()) {
    const whole = Array.from(glyph.children) as HTMLElement[];
    const [px, py] = halves.pivot;
    for (const side of [-1, 1]) {
      const half = document.createElement('span');
      const outline = halves.cut.split(', ');
      // The right half has the same edge, seen from the other side.
      const right = [...outline.slice(1, -1), '120% 120%', '120% -20%'];
      half.style.cssText = `position:absolute;inset:0;clip-path:polygon(${(side < 0 ? outline : right).join(', ')})`;
      half.append(...whole.map((each) => each.cloneNode(true)));
      glyph.append(half);
      runs.push(half.animate(frames(motion.ms, (t) => {
        const { x, r } = halves.at(t);
        return { transform: `translate(${pair([side * (x + px), py], DRAWN)}) rotate(${n(side * r)}deg) translate(${pair([-side * px, -py], DRAWN)})` };
      }), { duration: motion.ms, delay: arrives }));
      undo.push(() => half.remove());
    }
    for (const each of whole) each.style.visibility = 'hidden';
    undo.push(() => { for (const each of whole) each.style.removeProperty('visibility'); });
  }
  if (pupils) {
    const at = performance.now() + arrives;
    wentRound.set(home, at);
    const turning = goRound(home, at);
    if (turning) runs.push(turning);
  }
  let over: Promise<unknown>[] = [main.finished];
  if (bits) {
    const holder = rise(home, middleOf(home));
    flown.add(holder);
    over = [...over, ...bits().map((bit) => throwBit(holder, bit, unit, arrives))];
  }
  if (on && canAnimate(on)) {
    if (fresh) runs.push(on.animate([{ transform: 'scale(0.4)', opacity: 0 }, { transform: 'none', opacity: 1 }], { duration: 240, delay: Math.max(0, arrives - 40), easing: 'cubic-bezier(0.22, 1, 0.36, 1)', fill: 'backwards' }));
    if (thud) runs.push(on.animate([{ translate: '0 0' }, { translate: '0 1.25px', offset: 0.3, easing: 'ease-in-out' }, { translate: '0 0' }], { duration: 190, delay: arrives + thud, easing: 'ease-out' }));
  }
  void Promise.allSettled(over).then(() => { if (playing.get(home) === stop) stop(); });
}

/** What stood on `at` a moment ago goes: the eyes shut, anything else draws back. `glyph` is no longer on the page. */
export function leaveEmoji(home: HTMLElement, glyph: HTMLElement, at: { x: number; y: number }, size: number, eyes: boolean): void {
  if (!home.offsetWidth || document.hidden || prefersReducedMotion()) return;
  const holder = rise(home, at);
  const copy = copyInto(holder, glyph);
  const s = size / DRAWN;
  const shut = `scale(${s}, ${s * 0.1})`;
  const run = copy.animate(eyes
    ? [{ transform: `scale(${s}, ${s})`, opacity: 1 }, { transform: shut, opacity: 1, offset: 0.8 }, { transform: shut, opacity: 0 }]
    : [{ transform: `scale(${s}, ${s})`, opacity: 1 }, { transform: `scale(${s * 0.6}, ${s * 0.6})`, opacity: 0 }], { duration: 120, easing: 'ease-in', fill: 'forwards' });
  void run.finished.then(() => land(holder), () => land(holder));
}
