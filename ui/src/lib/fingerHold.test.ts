// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest';

import { FINGER_HELD_ATTRIBUTE, selectNothingWhileHeld } from './fingerHold';

const held = () => document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE);
const fire = (type: string, target: EventTarget = document.body) => target.dispatchEvent(new Event(type, { bubbles: true }));

afterEach(() => fire('pointerdown'));

describe('selectNothingWhileHeld', () => {
  it.each(['touchend', 'touchcancel', 'pointerup'])('holds from the press until %s, also when the page stops that event', (type) => {
    const stop = (event: Event) => event.stopPropagation();
    document.body.addEventListener(type, stop);
    selectNothingWhileHeld('touch');
    expect(held()).toBe(true);
    fire(type);
    expect(held()).toBe(false);
    document.body.removeEventListener(type, stop);
  });

  it('goes on when a scroll takes the pointer: the finger is still down', () => {
    selectNothingWhileHeld('touch');
    fire('pointercancel');
    expect(held()).toBe(true);
    fire('touchend');
    expect(held()).toBe(false);
  });

  it('ends with the next press when the lift was never heard', () => {
    selectNothingWhileHeld('touch');
    fire('pointerdown');
    expect(held()).toBe(false);
  });

  it('a second hold is ended by its own lift', () => {
    selectNothingWhileHeld('touch');
    selectNothingWhileHeld('touch');
    expect(held()).toBe(true);
    fire('touchend');
    expect(held()).toBe(false);
  });

  it('leaves a mouse and a pen alone', () => {
    selectNothingWhileHeld('mouse');
    selectNothingWhileHeld('pen');
    expect(held()).toBe(false);
  });
});
