// @vitest-environment jsdom
import { cleanup, render } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { Markdown } from '../components/ui/markdown';
import { diffLetters, drawVersion, firstChange } from './versionMarks';

afterEach(cleanup);

/** Draws `after` against `before`, both through the real renderer. */
function draw(before: string | null, after: string) {
  const { container } = render(
    <>
      <div>{before !== null && <Markdown content={before} interactive={false} />}</div>
      <div><Markdown content={after} interactive={false} /></div>
    </>,
  );
  const [was, now] = Array.from(container.children) as HTMLElement[];
  const page = document.createElement('div');
  const { anew } = drawVersion(page, now, before === null ? null : was);
  const of = (selector: string) => Array.from(page.querySelectorAll(selector)).map((each) => each.textContent);
  return { page, anew, out: of('del, [data-changed-piece="out"]'), in: of('ins, [data-changed-piece="in"]:not(input)') };
}

/** The page's words without what was taken out: exactly the new version, whatever was marked. */
function newWords(page: HTMLElement) {
  const copy = page.cloneNode(true) as HTMLElement;
  for (const gone of copy.querySelectorAll('del, [data-changed-piece="out"]')) gone.remove();
  return (copy.textContent ?? '').replace(/\s+/g, '');
}

describe('diffLetters', () => {
  it('keeps what both share and never splits a letter of two units', () => {
    expect(diffLetters('周一发，九点', '周一上午发，九点')).toEqual([
      { kind: 'same', text: '周一' }, { kind: 'in', text: '上午' }, { kind: 'same', text: '发，九点' },
    ]);
    expect(diffLetters('a🧭b', 'a🧪b')).toEqual([
      { kind: 'same', text: 'a' }, { kind: 'out', text: '🧭' }, { kind: 'in', text: '🧪' }, { kind: 'same', text: 'b' },
    ]);
  });

  it('counts two very long texts as replaced instead of comparing every letter', () => {
    expect(diffLetters('a'.repeat(5000), 'b'.repeat(5000)).map((part) => part.kind)).toEqual(['out', 'in']);
  });
});

describe('drawVersion', () => {
  it('draws the first version plain', () => {
    const { page, anew, out, in: come } = draw(null, 'Hello **there**');
    expect([anew, out, come, page.textContent]).toEqual([false, [], [], 'Hello there']);
    expect(page.querySelector('strong')?.textContent).toBe('there');
  });

  it('marks letters across the elements that hold them', () => {
    const { page, out, in: come } = draw('Ready on **Monday** at nine', 'Ready on **Friday** at ten');
    expect(newWords(page)).toBe('ReadyonFridayatten');
    expect(out.length).toBeGreaterThan(0);
    expect(come.length).toBeGreaterThan(0);
    expect(page.querySelector('strong ins, strong del')).not.toBeNull();
  });

  it('marks only the box of a line that was ticked, and draws it as the bubble does', () => {
    const { page, out, in: come } = draw('- [ ] outline\n- [ ] pictures', '- [x] outline\n- [ ] pictures');
    expect([out, come]).toEqual([[], []]);
    const boxes = Array.from(page.querySelectorAll('input'));
    expect(boxes.map((box) => box.checked)).toEqual([true, false]);
    expect(boxes.map((box) => box.dataset.changedPiece)).toEqual(['in', undefined]);
    expect(firstChange(page)).toBe(boxes[0]);
    expect(page.textContent).not.toMatch(/[☑☐]/);
  });

  it.each([
    ['the first', '- one\n- two\n- three', '- two\n- three', 'one', ['one', 'two', 'three']],
    ['the last', '- one\n- two\n- three', '- one\n- two', 'three', ['one', 'two', 'three']],
  ])('shows %s line taken out of a list where it stood', (_name, before, after, gone, lines) => {
    const { page, out } = draw(before, after);
    expect(out).toEqual([gone]);
    expect(Array.from(page.querySelectorAll('ul > li')).map((line) => line.textContent)).toEqual(lines);
  });

  it('shows a whole list and a whole table taken out', () => {
    const list = draw('Before the list, some words\n\n1. one\n2. two\n\nAfter the list, more words', 'Before the list, some words\n\nAfter the list, more words');
    expect(list.out).toEqual(['one', 'two']);
    expect(Array.from(list.page.querySelectorAll('ol > li'))).toHaveLength(2);
    expect(list.page.textContent!.replace(/\s+/g, ' ')).toMatch(/^Before.*one.*two.*After/);
    const table = draw('Enough words to be kept in both\n\n| a | b |\n|---|---|\n| c | d |', 'Enough words to be kept in both');
    expect(table.page.querySelectorAll('table [data-changed-piece="out"]')).toHaveLength(2);
  });

  it('sees a change in a line that holds a list of its own, and marks nothing when it only gets one', () => {
    const changed = draw('- prepare notes\n  - one', '- prepare the notes\n  - one');
    expect(newWords(changed.page)).toBe('preparethenotesone');
    expect(changed.in).toEqual(['the ']);
    const nested = draw('- prepare notes\n- later', '- prepare notes\n  - one\n- later');
    expect([nested.out, nested.in.map((each) => each?.trim())]).toEqual([[], ['one']]);
  });

  it('compares a table row cell by cell', () => {
    const { page, out, in: come } = draw('| plan | 5 minutes |\n|---|---|\n| relay | hourly |', '| plan | 15 minutes |\n|---|---|\n| relay | hourly |');
    expect([out, come]).toEqual([[], ['1']]);
    expect(page.querySelector('ins')?.closest('th')?.textContent).toBe('15 minutes');
  });

  it('keeps the frame of a code block', () => {
    const { page } = draw('```sh\nvibe update\n```', '```sh\nvibe update\nvibe status\n```');
    expect(page.querySelector('pre ins')?.textContent).toContain('vibe status');
    expect(page.querySelectorAll('pre')).toHaveLength(1);
  });

  it('stands plain when almost everything is new', () => {
    const { anew, out, in: come, page } = draw('一二三四五六七八九十', '完全不同的另外一句话。');
    expect([anew, out, come, page.textContent]).toEqual([true, [], [], '完全不同的另外一句话。']);
  });

  it.each([
    ['# T\n\npara one\n\n- a\n- b', '# T2\n\n- b\n- c\n\npara one more'],
    ['- [ ] a\n- [x] b\n\nend of it', '1. [x] a\n2. b\n\n> end of it all'],
    ['| a | b |\n|---|---|\n| 1 | 2 |', 'a b 1 2\n\n| a | b | c |\n|---|---|---|\n| 1 | 2 | 3 |'],
    ['one\n\ntwo\n\nthree', ''],
    ['', 'one\n\ntwo'],
  ])('never loses or changes a word of the new version (%#)', (before, after) => {
    const { page } = draw(before, after);
    const plain = draw(null, after);
    expect(newWords(page)).toBe(newWords(plain.page));
  });
});
