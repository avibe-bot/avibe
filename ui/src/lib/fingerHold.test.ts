// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import { FINGER_HELD_ATTRIBUTE, selectNothingWhileHeld } from './fingerHold';

const held = () => document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE);
const fire = (type: string, target: EventTarget = document.body, facts: object = {}) => (
  target.dispatchEvent(Object.assign(new Event(type, { bubbles: true }), facts))
);
let row: HTMLButtonElement;
const press = (pointerType = 'touch') => selectNothingWhileHeld({ pointerType, pointerId: 7, target: row });

beforeEach(() => {
  row = document.body.appendChild(document.createElement('button'));
});
afterEach(() => {
  fire('pointerdown');
  row.remove();
});

describe('selectNothingWhileHeld', () => {
  it.each(['touchend', 'touchcancel', 'pointerup'])('holds from the press until %s, also when the page stops that event', (type) => {
    const stop = (event: Event) => event.stopPropagation();
    document.body.addEventListener(type, stop);
    press();
    expect(held()).toBe(true);
    fire(type, document.body, { pointerId: 7 });
    expect(held()).toBe(false);
    document.body.removeEventListener(type, stop);
  });

  it('goes on when a scroll takes the pointer: the finger is still down', () => {
    press();
    fire('pointercancel', document.body, { pointerId: 7 });
    expect(held()).toBe(true);
    fire('touchend');
    expect(held()).toBe(false);
  });

  it('hears the lift on a row that has left the page', () => {
    press();
    row.remove();
    fire('touchend', row);
    expect(held()).toBe(false);
  });

  it('goes on while a second finger comes and goes', () => {
    press();
    fire('pointerdown', document.body, { pointerId: 8, isPrimary: false });
    fire('pointerup', document.body, { pointerId: 8 });
    fire('touchend', document.body, { touches: [{}] });
    expect(held()).toBe(true);
    fire('touchend', document.body, { touches: [] });
    expect(held()).toBe(false);
  });

  it('goes on when an opened sheet takes the focus, and ends when the App is left', () => {
    row.focus();
    press();
    row.blur();
    expect(held()).toBe(true);
    window.dispatchEvent(new Event('blur'));
    expect(held()).toBe(false);
    press();
    fire('visibilitychange', document);
    expect(held()).toBe(false);
  });

  it('ends with the next press when the lift was never heard, and that press holds again', () => {
    press();
    expect(held()).toBe(true);
    fire('pointerdown', document.body, { isPrimary: true });
    expect(held()).toBe(false);
    press();
    expect(held()).toBe(true);
  });

  it('leaves a mouse and a pen alone', () => {
    press('mouse');
    press('pen');
    expect(held()).toBe(false);
  });
});
