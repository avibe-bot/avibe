// @vitest-environment jsdom
import { cleanup, render } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { Markdown } from '../components/ui/markdown';
import { diffLetters, drawVersion, firstChange, readable } from './versionMarks';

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
  return { page, anew, out: of('[data-changed-piece="out"]'), in: of('[data-changed-piece="in"]:not(input)') };
}

/** The page's words without what was taken out: exactly the new version, whatever was marked. */
function newWords(page: HTMLElement) {
  const copy = page.cloneNode(true) as HTMLElement;
  for (const gone of copy.querySelectorAll('[data-changed-piece="out"]')) gone.remove();
  return (copy.textContent ?? '').replace(/\s+/g, '');
}

/** The page as nested brackets: what went out as -…-, what came in as +…+. */
function outline(node: Node): string {
  if (node instanceof Text) return node.data.trim();
  if (!(node instanceof HTMLElement)) return '';
  const inside = Array.from(node.childNodes, outline).filter(Boolean).join(' ');
  const mark = node.dataset.changedPiece === 'out' ? '-' : node.dataset.changedPiece === 'in' ? '+' : '';
  const name = /^(UL|OL|LI|BLOCKQUOTE|TABLE|THEAD|TBODY|TR|TD|TH|PRE)$/.test(node.tagName) ? node.tagName.toLowerCase() : '';
  return `${mark}${name ? `${name}(${inside})` : inside}${mark}`;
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

describe('readable', () => {
  /** ~taken out~ and [come in], as a person would read it. */
  const read = (before: string, after: string) =>
    readable(diffLetters(before, after)).map(({ kind, text }) => (kind === 'same' ? text : kind === 'out' ? `~${text}~` : `[${text}]`)).join('');

  it.each([
    ['single characters both happen to hold', '没有另发新消息，只替换这一条的内容。', '再更新一次，下一次就是最终版本。', '~没有另发新消息，只替换这一条的内容~[再更新一次，下一次就是最终版本]。'],
    ['what really stayed, beside them', '编辑测试：第 3 次编辑 ✅✅✅ 没有另发新消息，只替换内容。', '编辑测试：第 4 次编辑 ✅✅✅ 再更新一次，换个说法。', '编辑测试：第 ~3~[4] 次编辑 ✅✅✅ ~没有另发新消息，只替换内容~[再更新一次，换个说法]。'],
    ['a part of a word, not a whole one', 'Send the draft on Monday', 'Send my draft by Friday', 'Send ~the~[my] draft ~on Mon~[by Fri]day'],
    ['a small change', '周一发，三张图', '周一发，四张图', '周一发，~三~[四]张图'],
    ['the full stop inside a number', 'Upgraded 1.2.3 today.', 'Upgraded 4.5.6 today.', 'Upgraded ~1.2.3~[4.5.6] today.'],
    ['the full stop inside an abbreviation', 'Try e.g. apples.', 'Try i.e. apples.', 'Try ~e.g~[i.e]. apples.'],
    ['three dots between two words', 'Wait foo...bar now.', 'Wait baz...qux now.', 'Wait ~foo...bar~[baz...qux] now.'],
  ])('keeps no %s', (_name, before, after, expected) => {
    expect(read(before, after)).toBe(expected);
  });

  it('leaves a few small edits of one sentence where they are', () => {
    expect(read('Deploy v1.2 to staging on Monday at 3pm with Bob, and check all dashboards.', 'Deploy v1.3 to staging on Sunday at 4pm with Bob, and check all dashboards.')).toBe(
      'Deploy v1.~2~[3] to staging on ~Mo~[Su]nday at ~3~[4]pm with Bob, and check all dashboards.',
    );
  });

  it('marks a sentence as a whole when it would carry more changes than anybody reads, and only that one', () => {
    const before = 'We met on Monday. The red car and the old house and the big tree and the wet road and the low wall are here. All is well.';
    const after = 'We met on Monday. The new car and the tall house and the dead tree and the dry road and the high wall are here. All is well.';
    expect(read(before, after)).toBe(
      'We met on Monday.~ The red car and the old house and the big tree and the wet road and the low wall are here.~[ The new car and the tall house and the dead tree and the dry road and the high wall are here.] All is well.',
    );
  });

  it('never loses or moves a letter of either version', () => {
    for (const [before, after] of [['甲乙丙，丁戊。己庚', '甲丑丙，寅戊。己卯！'], ['', 'a b'], ['a. b! c', ''], ['x1 y2 z3', 'x4 y5 z6 w']]) {
      const parts = readable(diffLetters(before, after));
      const side = (kind: string) => parts.filter((part) => part.kind === 'same' || part.kind === kind).map((part) => part.text).join('');
      expect([side('out'), side('in')]).toEqual([before, after]);
    }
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

  it.each<[string, string, string, string]>([
    ['a line inside a loose list', '- parent\n\n  - child\n\n- sibling', '- parent\n\n- sibling', 'ul(li(parent ul(-li(child)-)) li(sibling))'],
    ['a code block inside a line', '- parent\n\n  ```\n  x = 1\n  ```\n\n- sibling', '- parent\n\n- sibling', 'ul(li(parent -pre(x = 1)-) li(sibling))'],
    ['a list inside a quote', '> p one\n>\n> - item\n>\n> p two', '> p one\n>\n> p two', 'blockquote(p one ul(-li(item)-) p two)'],
    ['paragraph, list, paragraph before a list', 'Start here\n\nPara A\n\n1. bullet\n\nPara B\n\n- kept', 'Start here\n\n- kept', 'Start here -Para A- ol(-li(bullet)-) -Para B- ul(li(kept))'],
    ['the first line of a loose list', '- first\n\n- second\n\n- third', '- second\n\n- third', 'ul(-li(first)- li(second) li(third))'],
    ['the last numbered line before a list', '1. one\n2. two\n\n- kept\n- also', '1. one\n\n- kept\n- also', 'ol(li(one) -li(two)-) ul(li(kept) li(also))'],
    ['a list inside a line', '- parent\n  - child', '- parent', 'ul(li(parent ul(-li(child)-)))'],
    ['the last paragraph of a quote', '> one\n>\n> two\n\noutside', '> one\n\noutside', 'blockquote(one -two-) outside'],
    ['a whole quote', 'before\n\n> said\n\nafter', 'before\n\nafter', 'before blockquote(-said-) after'],
    ['a whole table', 'before it all\n\n| a | b |\n|---|---|\n| c | d |\n| e | f |\n\nafter it all', 'before it all\n\nafter it all',
      'before it all table(thead(-tr(th(a) th(b))-) tbody(-tr(td(c) td(d))- -tr(td(e) td(f))-)) after it all'],
    ['two lines for one paragraph', 'Kept words here\n\n- one\n- two', 'Kept words here\n\nother', 'Kept words here ul(-li(one)- -li(two)-) +other+'],
  ])('leaves %s where it stood', (_name, before, after, expected) => {
    const { page, anew } = draw(before, after);
    expect([anew, outline(page).replace(/\s+/g, ' ')]).toEqual([false, expected]);
  });

  it('takes out the paragraph that went, and marks the letters in the one that was edited', () => {
    const { page, out } = draw('gone for good\n\nThe launch is on Monday', 'The launch is on Friday');
    expect(out[0]).toBe('gone for good');
    expect(page.querySelectorAll('p')).toHaveLength(2);
    expect(page.querySelectorAll('p')[1].querySelector('ins')).not.toBeNull();
  });

  it.each<[string, string, string, string[]]>([
    ['lines of one pattern', '- item 1: buy apples\n- item 2: buy oranges', '- item 2: buy oranges today', ['item 1: buy apples']],
    ['sentences of one pattern', 'Schedule the review on Monday with Bob.\n\nSchedule the review on Friday with Alice.',
      'Schedule the review on Friday with Alice tomorrow.', ['Schedule the review on Monday with Bob.']],
    ['a word above a long paragraph', 'ok\n\nThe quick brown fox jumps over the lazy dog and books a hotel.', 'The quick brown fox jumps over the lazy dog and books a hotel today.', ['ok']],
    ['a picture above it', '![](https://example.org/a.png)\n\nThe quick brown fox jumps over the lazy dog.', 'The quick brown fox jumps over the lazy dog today.', []],
  ])('strikes what went, not what stayed: %s', (_name, before, after, gone) => {
    const { anew, out, in: come } = draw(before, after);
    expect(anew).toBe(false);
    expect(out.filter((each) => each?.trim() && !each.includes('🖼'))).toEqual(gone);
    expect(come.map((each) => each?.trim())).toEqual([expect.stringMatching(/^(today|tomorrow)$/)]);
  });

  it('keeps a line and its long new list together', () => {
    const later = 'and later the rest of it, in the order we agreed on last week, with nothing left out';
    const { out, in: come } = draw(`- notes for Monday\n- ${later}`, `- notes for Monday\n${Array.from({ length: 9 }, (_, n) => `  - part ${n} of the plan`).join('\n')}\n- ${later}`);
    expect(out).toEqual([]);
    expect(come).toHaveLength(9);
  });

  it('goes on word by word when the letters get too dear, and does not call a kept message new', () => {
    const paragraph = (name: string, letter: string) => Array.from({ length: 200 }, (_, n) => `${letter}${(n * 7919) % 9973}${name}`).join(' ');
    const [one, two, three] = [paragraph('x', 'a'), paragraph('y', 'b'), paragraph('z', 'c')];
    const before = [one, `A ${two} A`, `A ${three} A`].join('\n\n');
    const after = [one.replace(/a(\d+)x/g, (whole, digits) => (Number(digits) % 2 ? `q${digits}w` : whole)), `B ${two} B`, `B ${three} B`].join('\n\n');
    const { anew, page } = draw(before, after);
    expect(anew).toBe(false);
    const marks = Array.from(page.querySelectorAll('p')).slice(1).map((each) => Array.from(each.querySelectorAll('ins, del'), (mark) => mark.textContent));
    expect(marks).toEqual([['A', 'B', 'A', 'B'], ['A', 'B', 'A', 'B']]);
  });

  it('stands plain when a table gives way to one that only shares letters with it', () => {
    expect(draw('| alpha | 100 |\n|---|---|\n| beta | 200 |', '| 210 | taged | x |\n|---|---|---|\n| 001 | halpa | y |').anew).toBe(true);
  });

  it('holds both versions whole, whatever was changed', () => {
    // A fixed row of numbers: the same cases on every run.
    let seed = 7;
    const roll = (n: number) => (seed = (seed * 16807) % 2147483647) % n;
    const word = () => ['plan', 'Monday', '周一', '发布', 'x = 1', '**bold**', '🧭', '`code`', 'three'][roll(9)];
    const words = () => Array.from({ length: 2 + roll(5) }, word).join(' ');
    const block: (() => string)[] = [
      words, words, () => `## ${words()}`,
      () => Array.from({ length: 1 + roll(4) }, () => `- ${words()}`).join('\n'),
      () => Array.from({ length: 1 + roll(3) }, () => `- ${words()}`).join('\n\n'),
      () => Array.from({ length: 1 + roll(4) }, (_, n) => `${n + 1}. ${words()}`).join('\n'),
      () => Array.from({ length: 1 + roll(4) }, () => `- [${roll(2) ? 'x' : ' '}] ${words()}`).join('\n'),
      () => `- ${words()}\n  - ${words()}\n  - ${words()}\n- ${words()}`,
      () => `> ${words()}\n>\n> - ${words()}\n>\n> ${words()}`,
      () => `| ${word()} | ${word()} |\n|---|---|\n| ${words()} | ${word()} |\n| ${word()} | ${word()} |`,
      () => `\`\`\`\n${words()}\n${words()}\n\`\`\``,
    ];
    const squeeze = (root: HTMLElement, without?: 'in' | 'out') => {
      const copy = root.cloneNode(true) as HTMLElement;
      if (without) for (const each of copy.querySelectorAll(`[data-changed-piece="${without}"]:not(input)`)) each.remove();
      return (copy.textContent ?? '').replace(/\s+/g, '');
    };
    let marked = 0;
    for (let round = 0; round < 120; round += 1) {
      const before = Array.from({ length: 2 + roll(5) }, () => block[roll(block.length)]());
      const after = before.flatMap((each) => [[each], [each], [], [block[roll(block.length)]()], [each, words()], [each.replace(/plan|周一/, word)]][roll(6)]);
      const { page, anew } = draw(before.join('\n\n'), after.join('\n\n'));
      const [was, now] = [before, after].map((text) => draw(null, text.join('\n\n')).page);
      const plain = [squeeze(was), squeeze(now)];
      if (!anew && outline(was) !== outline(now)) expect(firstChange(page), `${before.join('\n\n')}\n=====\n${after.join('\n\n')}`).not.toBeNull();
      cleanup();
      expect(squeeze(page, 'out'), `${before.join('\n\n')}\n=====\n${after.join('\n\n')}`).toBe(plain[1]);
      if (anew) continue;
      marked += 1;
      expect(squeeze(page, 'in'), `${before.join('\n\n')}\n=====\n${after.join('\n\n')}`).toBe(plain[0]);
      for (const line of page.querySelectorAll('li')) expect(line.parentElement?.tagName).toMatch(/^[UO]L$/);
      for (const row of page.querySelectorAll('tr')) expect(row.parentElement?.tagName).toMatch(/^T(HEAD|BODY)$/);
    }
    expect(marked).toBeGreaterThan(50);
  }, 60_000);

  it('keeps the numbers of the new version when a numbered line went out', () => {
    const { page } = draw('3. one\n4. two\n5. three', '3. two\n4. three');
    expect(Array.from(page.querySelectorAll('li'), (line) => [line.getAttribute('value'), line.textContent])).toEqual([['3', 'one'], ['3', 'two'], ['4', 'three']]);
  });

  it('shows a table that lost a column as another table, never a cell glued to its neighbour', () => {
    const { page, anew } = draw('| Name | Age | City |\n|---|---|---|\n| Alice | 30 | Paris |', '| Name | Age |\n|---|---|\n| Alice | 30 |');
    expect(anew).toBe(false);
    expect(outline(page)).toBe(
      'table(thead(-tr(th(Name) th(Age) th(City))-) tbody(-tr(td(Alice) td(30) td(Paris))-)) table(thead(+tr(th(Name) th(Age))+) tbody(+tr(td(Alice) td(30))+))',
    );
    expect(page.querySelectorAll('.vr-table-scroll')).toHaveLength(2);
  });

  it('marks nothing when a list only gets blank lines between its lines', () => {
    const { out, in: come } = draw('- one\n- two', '- one\n\n- two');
    expect([out, come]).toEqual([[], []]);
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

  it.each([
    ['on its own', ''],
    ['inside a line', '  '],
  ])('marks code that was only indented otherwise, %s', (_name, indent) => {
    const code = (log: string) => `${indent ? '- steps\n\n' : ''}${['```py', 'if ready:', '    send()', `${log}log()`, '```'].map((line) => indent + line).join('\n')}`;
    const { page, anew, out, in: come } = draw(code('    '), code(''));
    expect([anew, out, come]).toEqual([false, ['    '], []]);
    expect(firstChange(page)?.closest('pre')).not.toBeNull();
  });

  it('marks words that only moved into the next cell, or into the line before', () => {
    const cells = draw('| a | b |\n|---|---|\n| 1 | 23 |', '| a | b |\n|---|---|\n| 12 | 3 |');
    expect([cells.out, cells.in]).toEqual([['2'], ['2']]);
    const lines = draw('Two things are left to do\n\n- pictures\n- links', 'Two things are left to do\n\n- pictures links');
    expect(firstChange(lines.page)).not.toBeNull();
    expect(lines.page.querySelectorAll('li')).toHaveLength(2);
  });

  it('keeps the frame of a code block', () => {
    const { page } = draw('```sh\nvibe update\n```', '```sh\nvibe update\nvibe status\n```');
    expect(page.querySelector('pre ins')?.textContent).toContain('vibe status');
    expect(page.querySelectorAll('pre')).toHaveLength(1);
  });

  it('takes a message\'s own strikethrough for no change', () => {
    const { page, out, in: come } = draw('~~old plan~~ stays\n\nsent on Monday', '~~old plan~~ stays\n\nsent on Mondays');
    expect([out, come]).toEqual([[], ['s']]);
    expect(page.querySelector('del')?.textContent).toBe('old plan');
    expect(firstChange(page)?.textContent).toBe('s');
  });

  // Without its limits this takes gigabytes and minutes; how long it takes with them depends on the machine.
  it('gets through very long lists and long texts that share little', () => {
    const plainList = (from: number, count: number) => {
      const root = document.createElement('div');
      root.innerHTML = `<div class="vr-markdown"><ul>${Array.from({ length: count }, (_, n) => `<li>line ${from + n}</li>`).join('')}</ul></div>`;
      return root;
    };
    const page = document.createElement('div');
    // One line of 3000 changed; then every line another one; then twenty long paragraphs wholly different.
    const other = plainList(0, 3000);
    other.querySelectorAll('li')[1500].textContent = 'line 1500 and more';
    expect(drawVersion(page, other, plainList(0, 3000)).anew).toBe(false);
    expect(Array.from(page.querySelectorAll('[data-changed-piece]')).map((each) => each.textContent)).toEqual([' and more']);
    drawVersion(page, plainList(9000, 1000), plainList(0, 1000));
    expect(page.querySelectorAll('li:not([data-changed-piece="out"])')).toHaveLength(1000);
    const paragraphs = (letters: string) => {
      const root = document.createElement('div');
      root.innerHTML = Array.from({ length: 20 }, () => `<p>${letters.repeat(500)}</p>`).join('');
      return root;
    };
    expect(drawVersion(page, paragraphs('cd'), paragraphs('ab')).anew).toBe(true);
  }, 60_000);

  it('marks a short message that kept its beginning, though more than half of it is new', () => {
    const { anew, out, in: come, page } = draw('进度：第 2 / 5 步 ✅✅ 图都换好了，接着写英文版的说明。', '进度：第 3 / 5 步 ✅✅✅ 英文写完，剩下核对链接。');
    expect(anew).toBe(false);
    expect([out.length > 0, come.length > 0]).toEqual([true, true]);
    expect(newWords(page)).toBe('进度：第3/5步✅✅✅英文写完，剩下核对链接。');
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
