import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { notePageFirst, notePageHold, setPageWhyReader, takePageReport, type PageWhy } from './pageReport';

describe('the page report', () => {
  let stop: () => void = () => {};
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    stop();
    vi.useRealTimers();
  });

  it('has nothing to send for a page that gives no reason', () => {
    expect(takePageReport()).toBeNull();
    stop = setPageWhyReader(() => null);
    expect(takePageReport()).toBeNull();
  });

  it('sends a word when it changes, and the same word again only after ten seconds', () => {
    let word: PageWhy = 'no_path';
    stop = setPageWhyReader(() => word);
    expect(takePageReport()).toBe('no_path');
    expect(takePageReport()).toBeNull();
    vi.advanceTimersByTime(9_999);
    expect(takePageReport()).toBeNull();
    // A change is sent at once, and so is the change back.
    word = 'quiet_request';
    expect(takePageReport()).toBe('quiet_request');
    word = 'no_path';
    expect(takePageReport()).toBe('no_path');
    vi.advanceTimersByTime(10_000);
    expect(takePageReport()).toBe('no_path');
  });

  it('says a hold once, with the word, whether or not the word is due', () => {
    stop = setPageWhyReader(() => 'on_path');
    expect(takePageReport()).toBe('on_path');
    notePageHold(37.4);
    expect(takePageReport()).toBe('on_path;hold=37');
    expect(takePageReport()).toBeNull();
    // Within the instance's bounds, and of two holds the later.
    notePageHold(5_000);
    notePageHold(-3);
    expect(takePageReport()).toBe('on_path;hold=0');
    notePageHold(5_000);
    expect(takePageReport()).toBe('on_path;hold=1000');
  });

  it('says a return\'s first answer once, after the rest, whether or not the word is due', () => {
    stop = setPageWhyReader(() => 'on_path');
    expect(takePageReport()).toBe('on_path');
    notePageFirst(1480.6, 'other', 1000);
    expect(takePageReport()).toBe('on_path;first=1481;via=other;held=1000');
    expect(takePageReport()).toBeNull();
    // With the next return's hold in one report, within the instance's
    // bounds, and of two first answers the later.
    notePageFirst(400, 'other', 300);
    notePageFirst(90_000, 'direct', 5_000);
    notePageHold(42);
    expect(takePageReport()).toBe('on_path;hold=42;first=60000;via=direct;held=1000');
    expect(takePageReport()).toBeNull();
  });

  it('keeps no first answer for a page that has no word', () => {
    notePageFirst(400, 'direct', 300);
    stop = setPageWhyReader(() => 'idle');
    expect(takePageReport()).toBe('idle');
  });

  it('keeps no hold for a page that has no word', () => {
    notePageHold(40);
    stop = setPageWhyReader(() => 'idle');
    expect(takePageReport()).toBe('idle');
  });

  it('starts again with a new reader', () => {
    stop = setPageWhyReader(() => 'idle');
    expect(takePageReport()).toBe('idle');
    stop();
    expect(takePageReport()).toBeNull();
    stop = setPageWhyReader(() => 'idle');
    expect(takePageReport()).toBe('idle');
  });
});
