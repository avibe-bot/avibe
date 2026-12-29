/** @vitest-environment jsdom */
// One thread, open. What it must hold: a sentence above the letters is true in every state and is said of the one
// it is about, a long thread is one screen, the answer to a tap stands where the finger is, nobody proved a name
// gets nothing of that name, a name is a button only where it leads somewhere, and a letter of ours that waits
// offers each thing once and hands his answer over as he left it. What the single letters' pages said is not lost.
import { cleanup, fireEvent, render, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';

import { SendLetterCard, ThreadView, type ThreadViewProps } from './ThreadView';
import type { MailLetter, MailParty, MailThread } from './threadsModel';

const NOW = Date.parse('2026-11-01T08:00:00Z');
const partner = { bot: 'main', name: 'Vibey', address: 'vibey@home.example' };
const zhou: MailParty = { kind: 'address', name: '周琪', address: 'zhouqi@night.example', proven: true };
const notLi: MailParty = { kind: 'address', name: null, address: 'li@acme.example', proven: false, known: '李工' };
const chen: MailParty = { kind: 'person', id: 'p1', name: '陈敏', address: 'chen@harbor.example', proven: true };
const noSender: MailParty = { kind: 'address', name: null, address: 'unknown@unknown.invalid', proven: false, nobody: true };

let made = 0;
const letter = (mine: boolean, who: MailParty, extra: Partial<MailLetter> = {}): MailLetter => ({
  id: `l${(made += 1)}`,
  at: new Date(NOW - (1000 - made) * 60_000).toISOString(),
  mine,
  who,
  text: `letter ${made}`,
  files: [],
  ...extra,
});
const strange = (letters: MailLetter[], extra: Partial<MailThread> = {}): MailThread => ({
  id: 't1',
  subject: '现场的照片',
  partner,
  letters,
  unread: false,
  box: 'strangers',
  reason: 'outside',
  deleteOn: new Date(NOW + 20 * 86_400_000).toISOString(),
  ...extra,
});

const nothing = () => undefined;
const view = (thread: MailThread, props: Partial<ThreadViewProps> = {}) => (
  <ThreadView thread={thread} now={NOW} finePointer={false} open={new Set()} onToggle={nothing} unfolded={false} onUnfold={nothing} onAddPerson={nothing} onBlock={nothing} {...props} />
);
const status = () => [...document.querySelectorAll('[data-thread-status]')].map((each) => each.textContent).join('|');
const facts = () => [...document.querySelectorAll('[data-thread-facts]')].map((each) => each.textContent).join('|');

describe('a mail thread, open', () => {
  beforeEach(() => i18n.changeLanguage('zh'));
  afterEach(cleanup);

  it('says that the partner was not woken only until our partner has written in it, and the day of deletion whenever there is one', () => {
    render(view(strange([letter(false, zhou)])));
    expect(facts()).toBe('不在通讯录里，以后来信不叫醒伙伴，也不提醒你。');
    expect(status()).toContain('自动删除');
    cleanup();
    render(view(strange([letter(false, zhou), letter(true, zhou, { state: 'sent' })], { deleteOn: null })));
    expect(status()).toBe('不在通讯录里');
    expect(facts()).toBe('');
    cleanup();
    // A letter of ours older than the ones that are loaded counts, and a day of deletion that is there is shown.
    render(view(strange([letter(false, zhou)], { ours: true })));
    expect(status()).not.toContain('没有叫醒');
    expect(status()).toContain('不在通讯录里');
    expect(status()).toContain('自动删除');
  });

  it('says a warning of the one who wrote the newest letter that came, not of whoever stands first', () => {
    render(view(strange([letter(false, zhou), letter(false, notLi)], { reason: 'outside_posing', about: notLi })));
    expect(status()).toContain('李工');
    expect(status()).toContain('acme.example');
    expect(facts()).toContain('用别的办法问一声');
    expect(document.querySelector('[data-thread-act="add"]')).toBeNull();
  });

  it('shows a letter that is being sent as a letter with its own line: it does not wait for him, and may be talked about', () => {
    render(view(strange([letter(false, zhou), letter(true, zhou, { state: 'sending' })], { box: 'all', reason: null, deleteOn: null }), { onTalk: nothing }));
    expect(document.querySelector('[data-letter-waits]')).toBeNull();
    expect(document.querySelector('[data-letter-asks]')).toBeNull();
    expect(document.querySelector('[data-letter-state="sending"]')?.textContent).toContain('正在发送');
    expect(document.querySelectorAll('[data-letter-talk]')).toHaveLength(1);
  });

  it('makes a name a way to that one\'s letters only where it leads somewhere', () => {
    const all = { box: 'all' as const, reason: null, deleteOn: null };
    render(view(strange([letter(false, zhou)], all), { onOpenPerson: nothing }));
    expect(document.querySelector('[data-letter-name]')).toBeNull();
    cleanup();
    render(view(strange([letter(false, chen)], all), { onOpenPerson: nothing }));
    expect(document.querySelector('[data-letter-name]')?.textContent).toBe('陈敏');
    cleanup();
    // Among strangers a name leads to the other letters of the same writer in that box.
    render(view(strange([letter(false, zhou)]), { onOpenPerson: nothing }));
    expect(document.querySelector('[data-letter-name]')?.textContent).toBe('周琪');
  });

  it('says of junk why it lies there and who judged it, and hands over what he blocked himself without calling it "not junk"', () => {
    const junk = { box: 'junk' as const, deleteOn: null };
    render(view(strange([letter(false, zhou)], { ...junk, reason: 'advertising' }), { onNotJunk: nothing, onNotJunkAll: nothing }));
    expect(facts()).toContain('没有告诉Vibey');
    expect(facts()).toContain('可能会错');
    expect(document.querySelector('[data-thread-act="notjunk"]')?.textContent).toBe('不是垃圾，交给Vibey');
    expect(document.querySelector('[data-thread-act="notjunkall"]')).not.toBeNull();
    cleanup();
    render(view(strange([letter(false, zhou)], { ...junk, reason: 'blocked' }), { onNotJunk: nothing }));
    expect(status()).toBe('你拉黑的');
    expect(document.querySelector('[data-thread-act="notjunk"]')?.textContent).toBe('交给Vibey');
    expect(document.querySelector('[data-thread-act="notjunkall"]')).toBeNull();
    cleanup();
    render(view(strange([letter(false, zhou)], { ...junk, reason: 'scam' }), { onNotJunk: nothing, partnerGone: true }));
    expect(document.querySelector('[data-thread-partner-gone]')?.textContent).toContain('已经不是伙伴了');
    expect(document.querySelector('[data-thread-act="notjunk"]')).toBeNull();
  });

  it('names nobody on a mail without a sender: no address, no "unverified", nothing to add or to block', () => {
    render(view(strange([letter(false, noSender)], { addable: false })));
    expect(facts()).toContain('没有能用的寄信地址');
    expect(document.body.textContent).not.toContain('unknown.invalid');
    expect(document.querySelector('[data-unproven]')).toBeNull();
    expect(document.querySelector('[data-letter-address]')).toBeNull();
    expect(document.querySelector('[data-thread-act]')).toBeNull();
  });

  it('says of another Avibe that is not in Contacts what its letters are, also among all the letters', () => {
    const avibe: MailParty = { kind: 'stranger', name: '阿树', address: 'shu@tree-lab', proven: true };
    render(view(strange([letter(true, avibe), letter(false, avibe)], { box: 'all', reason: null, deleteOn: null })));
    expect(facts()).toContain('不在通讯录里。');
    expect(facts()).toContain('tree-lab');
    cleanup();
    // Only ours so far: nothing came, so nothing is said of where it came from.
    render(view(strange([letter(true, avibe)], { box: 'all', reason: null, deleteOn: null })));
    expect(document.querySelector('[data-thread-facts]')).toBeNull();
  });

  it('folds the middle of a long thread into one line that opens it', () => {
    const onUnfold = vi.fn();
    render(view(strange(Array.from({ length: 8 }, (_, index) => letter(index % 2 === 1, zhou))), { onUnfold }));
    expect(document.querySelectorAll('[data-letter-open]')).toHaveLength(1);
    expect(document.querySelectorAll('[data-letter-folded]')).toHaveLength(3);
    const earlier = document.querySelector<HTMLElement>('[data-thread-earlier]');
    expect(earlier?.textContent).toContain('4');
    fireEvent.click(earlier!);
    expect(onUnfold).toHaveBeenCalledTimes(1);
  });

  it('answers the tap that adds the person in the place of the button, when the thread is no stranger\'s any more', async () => {
    const onAddPerson = vi.fn();
    const thread = strange([letter(false, zhou)]);
    const shown = render(view(thread, { onAddPerson }));
    fireEvent.click(document.querySelector<HTMLElement>('[data-thread-act="add"]')!);
    expect(onAddPerson).toHaveBeenCalledWith('zhouqi@night.example');
    shown.rerender(view({ ...thread, box: 'all', reason: null, deleteOn: null }, { onAddPerson }));
    await waitFor(() => expect(document.querySelector('[data-thread-added]')?.textContent).toBe('已在通讯录'));
    expect(document.querySelector('[data-thread-act]')).toBeNull();
    expect(status()).toBe('');
  });

  it('says that somebody stands in Contacts only when he does: a dialog opened, or the address was refused', async () => {
    const onAddPerson = vi.fn().mockResolvedValue(false);
    const thread = strange([letter(false, zhou)]);
    render(view(thread, { onAddPerson }));
    fireEvent.click(document.querySelector<HTMLElement>('[data-thread-act="add"]')!);
    await Promise.resolve();
    expect(document.querySelector('[data-thread-added]')).toBeNull();
    expect(document.querySelector('[data-thread-act="add"]')).toBeTruthy();
  });

  it('does not offer the letters of a name on a letter nobody proved, and says that it is not proven', () => {
    render(view(strange([letter(false, notLi)], { reason: 'outside_posing' }), { onOpenPerson: nothing }));
    expect(document.querySelector('[data-letter-name]')).toBeNull();
    expect(document.querySelector('[data-unproven]')?.textContent).toBe('没验证');
    expect(document.querySelector('[data-thread-act="add"]')).toBeNull();
  });

  it('offers adding to Contacts once: in the head of a stranger\'s thread, beside Send only where the head has none', () => {
    render(view(strange([letter(false, zhou), letter(true, zhou, { state: 'asks' })])));
    expect(document.querySelectorAll('[data-thread-act="add"]')).toHaveLength(1);
    expect(document.querySelectorAll('[data-send="add"]')).toHaveLength(0);
    cleanup();
    render(view(strange([letter(true, zhou, { state: 'asks', first: true })], { box: 'all', reason: null, deleteOn: null })));
    expect(document.querySelectorAll('[data-thread-act="add"]')).toHaveLength(0);
    expect(document.querySelectorAll('[data-send="add"]')).toHaveLength(1);
  });

  it('shows on a letter of ours the name its receiver reads, whatever its partner is called by now', () => {
    render(view(strange([letter(true, zhou, { state: 'sent', fromName: '歪比（alex 的 AI）' })], { box: 'all', reason: null, deleteOn: null })));
    expect(document.querySelector('[data-letter]')?.textContent).toContain('歪比（alex 的 AI）');
  });

  it('hands his answer over for the letter he saw', () => {
    const onDecide = vi.fn();
    const waiting = letter(true, zhou, { state: 'asks', text: '照片收到了。' });
    render(view(strange([letter(false, zhou), waiting]), { onDecide }));
    expect([...document.querySelectorAll('[data-letter-body]')].pop()?.textContent).toBe('照片收到了。');
    fireEvent.click(document.querySelector<HTMLElement>('[data-send="send"]')!);
    expect(onDecide).toHaveBeenCalledWith(waiting.id, 'send', undefined);
    expect(document.querySelector('select')).toBeNull();  // One address: the letter's head says it.
  });

  it('lets him send it from another address of the partner', () => {
    const onDecide = vi.fn();
    const waiting = letter(true, zhou, { state: 'asks', froms: ['pm@alex', 'jobs@alex'] });
    render(view(strange([letter(false, zhou), waiting]), { onDecide }));
    fireEvent.change(document.querySelector('select')!, { target: { value: 'jobs@alex' } });
    fireEvent.click(document.querySelector<HTMLElement>('[data-send="send"]')!);
    expect(onDecide).toHaveBeenCalledWith(waiting.id, 'send', 'jobs@alex');
  });

  it('offers talking to the partner about a letter of ours too, but not about one that still waits for his answer', () => {
    const onTalk = vi.fn();
    render(view(strange([letter(false, zhou), letter(true, zhou, { state: 'sent' })], { box: 'all', reason: null, deleteOn: null }), { onTalk }));
    expect(document.querySelectorAll('[data-letter-talk]')).toHaveLength(1);
    cleanup();
    render(view(strange([letter(false, zhou), letter(true, zhou, { state: 'asks' })], { box: 'all', reason: null, deleteOn: null }), { onTalk }));
    expect(document.querySelectorAll('[data-letter-talk]')).toHaveLength(0);
  });

  it('renders formatted outgoing ordinary mail HTML in SendLetterCard and open thread, and bare text when html is absent', () => {
    const html =
      '<p><strong>Friday</strong>, 3 pm:</p>'
      + '<ol><li value="3">the plan</li><li value="4">the money</li></ol>'
      + '<table><thead><tr><th>Item</th></tr></thead><tbody><tr><td>A</td></tr></tbody></table>'
      + '<p>See <a href="https://status.harbor.example/v4">notes</a> (https://status.harbor.example/v4)</p>'
      + '<pre><code>echo long_code_line_here\n</code></pre>';
    const formatted = letter(true, zhou, {
      state: 'asks',
      digest: 'abc123:def456',
      text: '**Friday**, 3 pm:\n\n3. the plan\n4. the money',
      html,
    });
    render(<SendLetterCard letter={formatted} partner={partner} subject="Plan" now={NOW} inContacts={false} />);
    const body = document.querySelector<HTMLElement>('[data-letter-body]')!;
    expect(body.getAttribute('data-letter-html')).toBe('ok');
    expect(body.hasAttribute('data-untrusted-markdown')).toBe(true);
    expect(body.querySelector('strong')?.textContent).toBe('Friday');
    expect(body.querySelector('ol > li')?.getAttribute('value')).toBe('3');
    expect(body.querySelector('table th')?.textContent).toBe('Item');
    expect(body.querySelector('a')?.getAttribute('href')).toBe('https://status.harbor.example/v4');
    expect(body.textContent).toContain('(https://status.harbor.example/v4)');
    expect(body.querySelector('pre > code')?.textContent).toContain('echo long_code_line_here');

    // Without html: bare text with Markdown marks left verbatim (no second Markdown parse).
    cleanup();
    const bare = letter(true, zhou, { state: 'asks', digest: 'abc123:none', text: '**not bold** and `code`' });
    render(<SendLetterCard letter={bare} partner={partner} subject="Bare" now={NOW} inContacts={false} />);
    const bareBody = document.querySelector<HTMLElement>('[data-letter-body]')!;
    expect(bareBody.getAttribute('data-letter-html')).toBeNull();
    expect(bareBody.querySelector('strong')).toBeNull();
    expect(bareBody.textContent).toBe('**not bold** and `code`');
  });

  it('shows the whole html string as plain text when html is not whole or fails E13, and strips marks in folded rows', () => {
    const truncated = '<p><strong>Friday</strong>, half';
    const broken = letter(true, zhou, { state: 'asks', text: '**Friday**, half', html: truncated });
    render(<SendLetterCard letter={broken} partner={partner} subject="Broken" now={NOW} inContacts={false} />);
    const body = document.querySelector<HTMLElement>('[data-letter-body]')!;
    expect(body.getAttribute('data-letter-html')).toBe('refused');
    expect(body.querySelector('strong')).toBeNull();
    expect(body.textContent).toBe(truncated);

    // Folded outgoing formatted letter strips Markdown marks via its valid HTML; incoming ordinary mail ignores html.
    cleanup();
    const older = letter(true, zhou, {
      id: 'l_old_fmt',
      state: 'sent',
      text: '**Friday**, 3 pm:\n\n1. the plan',
      html: '<p><strong>Friday</strong>, 3 pm:</p><ol><li value="1">the plan</li></ol>',
    });
    const incoming = letter(false, zhou, {
      id: 'l_in_ord',
      text: '**plain incoming**',
      html: '<p><strong>must be ignored</strong></p>',
    });
    render(view(strange([older, incoming], { box: 'all', reason: null, deleteOn: null }), { open: new Set([incoming.id]) }));
    const folded = document.querySelector<HTMLElement>('[data-letter-folded]')!;
    expect(folded.textContent).toContain('Friday, 3 pm: the plan');
    expect(folded.textContent).not.toContain('**');
    const inBody = document.querySelector<HTMLElement>(`[data-letter="${incoming.id}"] [data-letter-body]`)!;
    expect(inBody.querySelector('strong')).toBeNull();
    expect(inBody.textContent).toBe('**plain incoming**');
  });

  it('clamps long formatted HTML in SendLetterCard by height and expands on click', () => {
    const longText = Array.from({ length: 16 }, (_, i) => `- item ${i + 1}`).join('\n');
    const longHtml = `<ul>${Array.from({ length: 16 }, (_, i) => `<li>item ${i + 1}</li>`).join('')}</ul>`;
    const waiting = letter(true, zhou, { state: 'asks', text: longText, html: longHtml });
    render(<SendLetterCard letter={waiting} partner={partner} subject="Long" now={NOW} inContacts={false} />);
    expect(document.querySelector('[data-letter-body]')?.className).toContain('max-h-[15rem]');
    const expand = document.querySelector<HTMLButtonElement>('[data-letter-whole]')!;
    fireEvent.click(expand);
    expect(document.querySelector('[data-letter-body]')?.className).not.toContain('max-h-[15rem]');
    expect(document.querySelector('[data-letter-whole]')).toBeNull();
  });

  it('draws inline cid:N pictures from kept files in formatted mail while keeping every file listed underneath', () => {
    const waiting = letter(true, zhou, {
      state: 'asks',
      text: 'Look:\n\n![](photo.png)',
      html: '<p>Look:</p><p><img src="cid:1" alt="photo.png"></p>',
      files: [
        { id: 'pic_1', name: 'photo.png', size: 24_576, picture: { width: 800, height: 600 } },
        { id: 'doc_2', name: 'plan.pdf', size: 102_400 },
      ],
    });
    render(<SendLetterCard letter={waiting} partner={partner} subject="With photo" now={NOW} inContacts={false} />);
    const body = document.querySelector<HTMLElement>('[data-letter-body]')!;
    expect(body.getAttribute('data-letter-html')).toBe('ok');
    const inlineImg = body.querySelector('img');
    expect(inlineImg).not.toBeNull();
    expect(inlineImg?.getAttribute('alt')).toBe('photo.png');
    expect(inlineImg?.getAttribute('src')).toContain('/api/media/pic_1');

    // E19: every file stays in the list under the letter by name and size, and the inline picture is not duplicated as a thumbnail.
    const filesSection = document.querySelector<HTMLElement>('[data-letter-files]')!;
    expect(filesSection.textContent).toContain('photo.png');
    expect(filesSection.textContent).toContain('plan.pdf');
    expect(filesSection.querySelector('[data-letter-pictures]')).toBeNull();

    // Two that are too much together: the first is drawn, the other is its name in the text and stands in the list.
    cleanup();
    const large = { width: 9000, height: 5500 };
    const many = letter(true, zhou, { ...waiting, html: '<p><img src="cid:1" alt="a.png"> <img src="cid:2" alt="b.png"> <img src="cid:3" alt="c.png"></p>',
      files: ['a.png', 'b.png', 'c.png'].map((name, n) => ({ id: `pic_${n}`, name, size: 9_000, picture: large })) });
    render(<SendLetterCard letter={many} partner={partner} subject="Large" now={NOW} inContacts={false} />);
    expect([...document.querySelectorAll('[data-letter-body] img')].map((each) => each.getAttribute('alt'))).toEqual(['a.png', 'b.png']);
    expect(document.querySelector('[data-letter-body]')!.textContent).toContain('c.png');
    expect(document.querySelector('[data-letter-files]')!.textContent).toContain('c.png');

    // Anything else in <img> refuses the whole HTML string and shows it verbatim as plain text.
    cleanup();
    const badHtml = '<p><img src="https://evil.example/x.png" alt="photo.png"></p>';
    const bad = letter(true, zhou, { ...waiting, html: badHtml });
    render(<SendLetterCard letter={bad} partner={partner} subject="Bad img" now={NOW} inContacts={false} />);
    const badBody = document.querySelector<HTMLElement>('[data-letter-body]')!;
    expect(badBody.getAttribute('data-letter-html')).toBe('refused');
    expect(badBody.querySelector('img')).toBeNull();
    expect(badBody.textContent).toBe(badHtml);
  });
});
