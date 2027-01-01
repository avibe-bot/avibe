/** @vitest-environment jsdom */
// One thread, open. What it must hold: a sentence above the letters is true in every state and is said of the one
// it is about, a long thread is one screen, the answer to a tap stands where the finger is, nobody proved a name
// gets nothing of that name, a name is a button only where it leads somewhere, and a letter of ours that waits
// offers each thing once and hands his answer over as he left it. What the single letters' pages said is not lost.
import { cleanup, fireEvent, render, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';

import { SendLetterCard, ThreadView, type ThreadViewProps } from './ThreadView';
import { PartyFace } from './PartyFace';
import { canonicalContactAddress, contactAddressHue } from '../friendsModel';
import { parseThread } from '../../letters/threadsApi';
import type { MailLetter, MailParty, MailThread } from './threadsModel';

const NOW = Date.parse('2026-11-01T08:00:00Z');
const partner = { bot: 'main', name: 'Vibey', address: 'vibey@home.example' };
const zhou: MailParty = { kind: 'address', name: '周琪', address: 'zhouqi@night.example', proven: true };
const notLi: MailParty = { kind: 'address', name: null, address: 'li@acme.example', proven: false, known: '李工' };
const chen: MailParty = { kind: 'person', id: 'p1', name: '陈敏', address: 'chen@harbor.example', proven: true };
const island: MailParty = { kind: 'friend', id: 'f1', name: '小岛', address: 'island@mia-studio', proven: true };
const shu: MailParty = { kind: 'stranger', name: '阿树', address: 'shu@tree-lab', proven: true };
const ownAvibe: MailParty = { kind: 'friend', id: 'o1', name: '工作机', address: 'main@work-mac', proven: true, own: true };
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
const newestOpen = (thread: MailThread) => new Set(thread.letters.length ? [thread.letters[thread.letters.length - 1].id] : []);
const view = (thread: MailThread, props: Partial<ThreadViewProps> = {}) => (
  <ThreadView
    thread={thread}
    now={NOW}
    finePointer={false}
    open={newestOpen(thread)}
    onToggle={nothing}
    unfolded={false}
    onUnfold={nothing}
    onAddPerson={nothing}
    onBlock={nothing}
    {...props}
  />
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

  it('opens a card from the face for contacts, and a popover with whole address, copy, unproven line, and all-letters action for strangers', async () => {
    const originalClipboard = navigator.clipboard;
    const originalExecCommand = document.execCommand;
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    Object.defineProperty(document, 'execCommand', { configurable: true, value: vi.fn().mockReturnValue(false) });

    try {
      const onOpenCard = vi.fn();
      const onOpenPerson = vi.fn();
      const all = { box: 'all' as const, reason: null, deleteOn: null };
      // Contact with a card: face opens card; no name or copy button in the head.
      render(view(strange([letter(false, chen)], all), { onOpenCard, onOpenPerson }));
      expect(document.querySelector('[data-letter-name]')).toBeNull();
      expect(document.querySelector('[data-letter-address]')).toBeNull();
      fireEvent.click(document.querySelector<HTMLElement>('[data-letter-face="card"]')!);
      expect(onOpenCard).toHaveBeenCalledWith(chen);
      cleanup();

      // Stranger in Strangers box (unproven): face opens popover with address, copy, unproven line, and all-of link.
      const unprovenZhou: MailParty = { ...zhou, proven: false };
      render(view(strange([letter(false, unprovenZhou)]), { onOpenCard, onOpenPerson }));
      expect(document.querySelector('[data-unproven]')?.tagName).toBe('SPAN');
      fireEvent.click(document.querySelector<HTMLElement>('[data-letter-face="popover"]')!);
      expect(document.querySelector('[data-popover-address]')?.textContent).toBe(unprovenZhou.address);
      expect(document.querySelector('[data-popover-unproven]')?.textContent).toContain('night.example');
      fireEvent.click(document.querySelector<HTMLElement>('[data-popover-copy]')!);
      await waitFor(() => expect(writeText).toHaveBeenCalledWith(unprovenZhou.address));
      fireEvent.click(document.querySelector<HTMLElement>('[data-popover-all]')!);
      expect(onOpenPerson).toHaveBeenCalledWith(unprovenZhou);
    } finally {
      Object.defineProperty(navigator, 'clipboard', { configurable: true, value: originalClipboard });
      Object.defineProperty(document, 'execCommand', { configurable: true, value: originalExecCommand });
    }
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
    expect(status()).toBe('已拉黑');
    expect(document.querySelector('[data-thread-act="notjunk"]')?.textContent).toBe('交给Vibey');
    expect(document.querySelector('[data-thread-act="notjunkall"]')).toBeNull();
    cleanup();
    render(view(strange([letter(false, zhou)], { ...junk, reason: 'scam' }), { onNotJunk: nothing, partnerGone: true }));
    expect(document.querySelector('[data-thread-partner-gone]')?.textContent).toContain('已经不是伙伴了');
    expect(document.querySelector('[data-thread-act="notjunk"]')).toBeNull();
  });

  it('names nobody on a mail without a sender: no address, no "unverified", no face button, nothing to add or to block', () => {
    render(view(strange([letter(false, noSender)], { addable: false }), { onOpenCard: nothing, onOpenPerson: nothing }));
    expect(facts()).toContain('没有能用的寄信地址');
    expect(document.body.textContent).not.toContain('unknown.invalid');
    expect(document.querySelector('[data-unproven]')).toBeNull();
    expect(document.querySelector('[data-letter-face]')).toBeNull();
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

  it('does not offer the letters of a name on a letter nobody proved, and keeps unproven as plain text in the head', () => {
    render(view(strange([letter(false, notLi)], { reason: 'outside_posing' }), { onOpenPerson: nothing }));
    expect(document.querySelector('[data-letter-name]')).toBeNull();
    expect(document.querySelector('[data-unproven]')?.textContent).toBe('没验证');
    expect(document.querySelector('[data-thread-act="add"]')).toBeNull();
    fireEvent.click(document.querySelector<HTMLElement>('[data-letter-face="popover"]')!);
    expect(document.querySelector('[data-popover-unproven]')?.textContent).toContain('acme.example');
    expect(document.querySelector('[data-popover-all]')).toBeNull();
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

  describe('files that go before their letter', () => {
    /** The thread as the server tells it. */
    const told = (up: object | null, more: object = {}) => parseThread({
      id: 't1', subject: '', box: 'all', partner: { bot: 'main', name: 'Vibey', address: 'vibey@home' }, people: [island], newest: { id: 'l1' },
      letters: [{ id: 'l1', mine: true, who: island, at: new Date(NOW).toISOString(), text: '见附件。', files: [{ name: 'a.mov', size: 100 }], delivery: { state: 'files' }, up, ...more }],
    })!;
    const said = () => [...document.querySelectorAll('[data-files-up] p')].map((each) => each.textContent);
    const show = (up: object | null, more?: object) => { cleanup(); render(view(told(up, more))); };

    it('says how far they are, and never that all of it is through while the letter still waits', () => {
      for (const [gone, words] of [[0, '正在传文件。传完，信才寄出。'], [40, '正在传文件，40%。传完，信才寄出。'], [100, '正在传文件，99%。传完，信才寄出。']] as const) {
        show({ gone, size: 100, why: null });
        expect(said()).toEqual([words]);
        // The hundredths are not read out one by one.
        expect(document.querySelector('[data-files-up][role="status"]')).toBeNull();
      }
    });

    it('says why they rest, and until when they are tried', () => {
      const until = new Date(NOW + 6 * 86_400_000).toISOString();
      show({ gone: 40, size: 100, why: 'no_such_file', name: 'a.mov', until });
      expect(said()).toEqual(['停在 40%。a.mov 不在原来的地方了。放回去，或者插上放它的硬盘，就会接着传。', '11 月 7 日还没传完，这封信就不寄了。']);
      // What passes by itself is one sentence, whatever it is.
      for (const why of ['receiver_full', 'day_full', 'store_unknown', 'a_word_of_a_later_version']) {
        show({ gone: 40, size: 100, why, until });
        expect(said()).toEqual(['停在 40%，过后自己接着传。', '11 月 7 日还没传完，这封信就不寄了。']);
      }
    });

    it('says how it ended, and no day any more', () => {
      const failed = { delivery: { state: 'failed', reason: 'file_changed' } };
      show({ gone: 40, size: 100, why: 'file_changed', name: 'a.mov', until: null, ended: true }, failed);
      expect(said()).toEqual(['没寄出：a.mov 在传完之前改过了，要重写一封']);
      show({ gone: 40, size: 100, why: 'a_word_of_a_later_version', ended: true }, failed);
      expect(said()).toEqual(['没寄出']);
    });

    it('is a letter like every other once they are through', () => {
      show(null, { delivery: { state: 'taken' } });
      expect(said()).toEqual([]);
      expect(document.querySelector('[data-letter-delivery]')?.getAttribute('data-letter-delivery')).toBe('taken');
      // The file is where the partner has it: named, and nothing to press.
      expect(document.querySelector('[data-letter-files]')?.textContent).toContain('a.mov');
      expect(document.querySelector('[data-letter-files] a, [data-letter-files] button')).toBeNull();
      const drawn = () => document.querySelector('[data-letter-files] svg') !== null;
      expect(drawn()).toBe(true);
      // Of an ordinary mail such a file is one that is gone, as ever.
      cleanup();
      render(view(strange([letter(true, chen, { state: 'sent', files: [{ name: 'a.mov', size: 100, id: null, picture: null }] })], { box: 'all', reason: null })));
      expect(document.querySelector('[data-letter-files]')?.textContent).toContain('a.mov');
      expect(drawn()).toBe(false);
    });

    it('tells him before his press that large files go first, and only where they do', () => {
      const card = (who: MailParty, size: number) => {
        cleanup();
        render(<SendLetterCard letter={letter(true, who, { state: 'asks', files: [{ name: 'a.mov', size, id: null, picture: null }] })} partner={partner} subject="" now={NOW} inContacts={false} />);
        return document.querySelector('[data-send-files]')?.textContent ?? null;
      };
      expect(card(shu, 1.5 * 1024 ** 3)).toBe('附件一共 1.5 GB。点发送以后先传文件，传完，信才寄出。');
      expect(card(shu, 25_000_000)).toBeNull();
      // An ordinary mail takes its files along.
      expect(card(zhou, 30_000_000)).toBeNull();
    });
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

  it('lets him send it from another address of the partner and updates the head', () => {
    const onDecide = vi.fn();
    const waiting = letter(true, zhou, { state: 'asks', from: 'pm@alex', froms: ['pm@alex', 'jobs@alex'] });
    render(view(strange([letter(false, zhou), waiting]), { onDecide }));
    expect(document.querySelector('[data-letter-from]')?.textContent).toBe('pm@alex');
    fireEvent.change(document.querySelector('select')!, { target: { value: 'jobs@alex' } });
    expect(document.querySelector('[data-letter-from]')?.textContent).toBe('jobs@alex');
    fireEvent.click(document.querySelector<HTMLElement>('[data-send="send"]')!);
    expect(onDecide).toHaveBeenCalledWith(waiting.id, 'send', 'jobs@alex');

    cleanup();
    render(
      <SendLetterCard
        letter={waiting}
        partner={partner}
        subject="跟进"
        now={NOW}
        inContacts={false}
        onDecide={onDecide}
      />,
    );
    expect(document.querySelector('[data-letter-from]')?.textContent).toBe('pm@alex');
    fireEvent.change(document.querySelector('select')!, { target: { value: 'jobs@alex' } });
    expect(document.querySelector('[data-letter-from]')?.textContent).toBe('jobs@alex');
  });

  it('offers talking to the partner about a letter of ours too, but not about one that still waits for his answer', () => {
    const onTalk = vi.fn();
    render(view(strange([letter(false, zhou), letter(true, zhou, { state: 'sent' })], { box: 'all', reason: null, deleteOn: null }), { onTalk }));
    expect(document.querySelectorAll('[data-letter-talk]')).toHaveLength(1);
    cleanup();
    render(view(strange([letter(false, zhou), letter(true, zhou, { state: 'asks' })], { box: 'all', reason: null, deleteOn: null }), { onTalk }));
    expect(document.querySelectorAll('[data-letter-talk]')).toHaveLength(0);
  });

  it('folds and unfolds every letter (including the newest) with one button per head, aria-expanded/aria-controls, chevron, and no nested buttons', () => {
    const older = letter(false, chen, { text: '第一封' });
    const newest = letter(true, chen, { state: 'sent', text: '最新一封' });
    const thread = strange([older, newest], { box: 'all', reason: null, deleteOn: null });
    const onToggle = vi.fn();
    const { rerender } = render(view(thread, { open: new Set([newest.id]), onToggle, onOpenCard: nothing, onOpenPartner: nothing }));

    // Zero nested buttons anywhere in the thread.
    expect(document.querySelector('button button')).toBeNull();
    expect(document.querySelectorAll('[data-letter-chevron]')).toHaveLength(2);

    const newestBtn = document.querySelector<HTMLButtonElement>(`[data-letter-toggle="${newest.id}"]`)!;
    expect(newestBtn.getAttribute('aria-expanded')).toBe('true');
    const controlsId = newestBtn.getAttribute('aria-controls');
    expect(controlsId).toBeTruthy();
    expect(document.getElementById(controlsId!)).not.toBeNull();

    // Tapping the newest letter's head folds it too.
    fireEvent.click(newestBtn);
    expect(onToggle).toHaveBeenCalledWith(newest.id);
    rerender(view(thread, { open: new Set(), onToggle, onOpenCard: nothing, onOpenPartner: nothing }));
    expect(document.querySelector(`[data-letter-toggle="${newest.id}"]`)?.getAttribute('aria-expanded')).toBe('false');
    expect(document.querySelectorAll('[data-letter-open]')).toHaveLength(0);
  });

  it('renders safe Markdown only for letters between Avibes (theirs and ours), and keeps ordinary mail plain text both ways', () => {
    const mdText = '**粗体** 与 [avibe.bot](https://evil.example/a)\n\n![图](https://cdn.example/x.png)';
    const all = { box: 'all' as const, reason: null, deleteOn: null };
    const cases: Array<[string, MailLetter, boolean, boolean]> = [
      ['incoming friend Avibe', letter(false, island, { text: mdText }), true, false],
      ['outgoing to friend Avibe', letter(true, island, { delivery: 'taken', text: mdText }), true, false],
      ['incoming stranger Avibe', letter(false, shu, { text: mdText }), true, false],
      ['incoming own Avibe', letter(false, ownAvibe, { text: mdText }), true, false],
      ['outgoing waiting letter to ordinary address (plain text)', letter(true, zhou, { state: 'asks', text: '**原样显示**' }), false, false],
      ['incoming ordinary address (plain text + marks)', letter(false, zhou, { text: '**不是粗体** (≠ https://evil.example/x)' }), false, true],
      ['incoming ordinary contact (plain text + marks)', letter(false, chen, { text: '**不是粗体** (≠ https://evil.example/y)' }), false, true],
    ];
    for (const [, item, expectMarkdown, expectMark] of cases) {
      render(view(strange([item], all)));
      if (expectMarkdown) {
        expect(document.querySelector('[data-untrusted-markdown]')).not.toBeNull();
        expect(document.querySelector('strong')?.textContent).toBe('粗体');
        expect(document.querySelectorAll('img')).toHaveLength(0);
        expect(document.querySelector('[data-untrusted-image]')).not.toBeNull();
      } else {
        expect(document.querySelector('[data-untrusted-markdown]')).toBeNull();
        expect(document.querySelector('strong')).toBeNull();
        expect(Boolean(document.querySelector('[data-link-remark]'))).toBe(expectMark);
      }
      cleanup();
    }
  });

  it('keeps an ordinary waiting letter plain text in SendLetterCard, and clamps a long Markdown Avibe card without breaking tables or code blocks', () => {
    // Ordinary mail waiting letter: exact plain text, whole receiver address as text.
    const ordinaryWaiting = letter(true, zhou, { state: 'asks', text: '**不要渲染**\n第二行' });
    render(
      <SendLetterCard
        letter={ordinaryWaiting}
        partner={partner}
        subject="回信"
        now={NOW}
        inContacts={false}
        onDecide={nothing}
      />,
    );
    expect(document.querySelector('[data-letter-recipient]')?.textContent).toContain(zhou.address);
    expect(document.querySelector('[data-letter-address]')).toBeNull();
    expect(document.querySelector('[data-untrusted-markdown]')).toBeNull();
    expect(document.querySelector('[data-letter-body]')?.textContent).toBe('**不要渲染**\n第二行');
    cleanup();

    // Avibe letter in SendLetterCard: Markdown rendered intact, says how many lines follow, expands in one tap.
    const longMd = [
      '编辑你好，',
      '',
      '以下是 **提纲**：',
      '',
      '| 章节 | 字数 |',
      '| --- | --- |',
      '| 一 | 800 |',
      '| 二 | 1200 |',
      '| 三 | 1000 |',
      '',
      '```ts',
      'const ready = true;',
      'console.log(ready);',
      '```',
      '',
      '谢谢。',
    ].join('\n');
    const avibeWaiting = letter(true, shu, { state: 'asks', text: longMd });
    render(
      <SendLetterCard
        letter={avibeWaiting}
        partner={partner}
        subject="投稿"
        now={NOW}
        inContacts={false}
        onDecide={nothing}
      />,
    );
    expect(document.querySelector('[data-letter-recipient]')?.textContent).toContain(shu.address);
    expect(document.querySelector('[data-untrusted-markdown] table')).not.toBeNull();
    expect(document.querySelector('[data-untrusted-markdown] pre code')?.textContent).toContain('console.log(ready);');
    const showAll = document.querySelector<HTMLButtonElement>('[data-letter-whole]');
    expect(showAll?.textContent).toBe('展开全文');
    fireEvent.click(showAll!);
    expect(document.querySelector('[data-letter-whole]')).toBeNull();
  });

  it('pins the toggled head on fold and adds a bottom cushion when the scroll container becomes too short', () => {
    const l1 = letter(false, chen, { text: 'a' });
    const l2 = letter(true, chen, { state: 'sent', text: 'long body' });
    const thread = strange([l1, l2], { box: 'all', reason: null, deleteOn: null });

    let currentTop = 120;
    const scrollBox = document.createElement('div');
    scrollBox.style.overflowY = 'auto';
    Object.defineProperty(scrollBox, 'scrollHeight', { configurable: true, get: () => 500 });
    Object.defineProperty(scrollBox, 'clientHeight', { configurable: true, get: () => 400 });
    let scrollTopValue = 100;
    Object.defineProperty(scrollBox, 'scrollTop', {
      configurable: true,
      get: () => scrollTopValue,
      set: (v: number) => {
        // Simulate browser clamping scrollTop at maxScroll (100) when page becomes too short.
        const clamped = Math.min(100, Math.max(0, v));
        currentTop -= clamped - scrollTopValue;
        scrollTopValue = clamped;
      },
    });
    document.body.appendChild(scrollBox);
    const rectSpy = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      if (this.getAttribute('data-letter-head') === l2.id) {
        return { top: currentTop, bottom: currentTop + 52, left: 0, right: 360, width: 360, height: 52, x: 0, y: currentTop, toJSON: () => ({}) } as DOMRect;
      }
      return { top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0, x: 0, y: 0, toJSON: () => ({}) } as DOMRect;
    });

    try {
      const { rerender } = render(view(thread, { open: new Set([l2.id]), onToggle: () => { currentTop = 200; } }), { container: scrollBox });
      fireEvent.click(scrollBox.querySelector<HTMLButtonElement>(`[data-letter-toggle="${l2.id}"]`)!);
      rerender(view(thread, { open: new Set(), onToggle: nothing }));
      // Container could not scroll past 100, so ThreadView applied an 80px outer bottom cushion.
      const outer = scrollBox.firstElementChild as HTMLElement;
      expect(outer.style.paddingBottom).toBe('80px');
    } finally {
      rectSpy.mockRestore();
      scrollBox.remove();
    }
  });

  it('draws light-ground address-derived hue faces in PartyFace while keeping gold question mark and grey no-sender icons', () => {
    const { container } = render(
      <>
        <PartyFace who={chen} size={32} />
        <PartyFace who={notLi} size={32} />
        <PartyFace who={noSender} size={32} />
      </>,
    );
    const colored = container.querySelector<HTMLElement>('[data-contact-avatar]');
    expect(colored).not.toBeNull();
    expect(colored?.className).toContain('bot-avatar-emoji');
    expect(colored?.style.getPropertyValue('--bot-hue')).toBe(String(contactAddressHue(chen.address)));
    expect(colored?.textContent).toBe('陈');
    expect(container.querySelector('[data-party-face="unproven"]')).not.toBeNull();
    expect(container.querySelector('[data-party-face="nobody"]')).not.toBeNull();
  });

  it('draws the face that a contact has sent, and never for somebody who only uses its address', () => {
    const avatar = { kind: 'emoji', emoji: '🦊', hue: 30 } as const;
    const { container } = render(
      <>
        <PartyFace who={{ ...chen, avatar }} size={32} />
        <PartyFace who={{ ...notLi, avatar }} size={32} />
      </>,
    );
    expect(container.textContent).toBe('🦊');
    expect(container.querySelector('[data-contact-avatar]')).toBeNull();
    expect(container.querySelector('[data-party-face="unproven"]')).not.toBeNull();
  });

  it('draws the coloured letter where a picture cannot be had, and tries another one', () => {
    const face = (url: string) => <PartyFace who={{ ...chen, avatar: { kind: 'image', url } }} size={32} />;
    const { container, rerender } = render(face('/api/mail/face?id=1'));
    fireEvent.error(container.querySelector('img')!);
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('[data-contact-avatar]')?.textContent).toBe('陈');
    rerender(face('/api/mail/face?id=2'));
    expect(container.querySelector('img')?.getAttribute('src')).toBe('/api/mail/face?id=2');
  });

  it('canonicalizes contact addresses for hue derivation: lowercase, without +tag, and short name@avibe regardless of suffix or display name', () => {
    expect(canonicalContactAddress('QA@Harbor')).toBe('qa@harbor');
    expect(canonicalContactAddress('qa@harbor.avibe.email')).toBe('qa@harbor');
    expect(canonicalContactAddress('QA+alerts@Harbor.Avibe.Email')).toBe('qa@harbor');
    expect(canonicalContactAddress('Alice+news@Example.COM')).toBe('alice@example.com');
    expect(canonicalContactAddress('harbor.avibe.email')).toBe('harbor');
    expect(contactAddressHue('qa@harbor')).toBe(contactAddressHue('QA+ops@harbor.avibe.email'));
    expect(contactAddressHue('alice@example.com')).toBe(contactAddressHue('Alice+tag@EXAMPLE.COM'));

    // Same address with a renamed display name keeps the same hue; two people of the same name with different addresses can differ.
    const renamedChen: MailParty = { ...chen, name: '陈总' };
    const otherChen: MailParty = { ...chen, id: 'p2', address: 'chenmin@other-studio.example' };
    const first = render(<PartyFace who={chen} size={32} />);
    const hue1 = first.container.querySelector<HTMLElement>('[data-contact-avatar]')?.style.getPropertyValue('--bot-hue');
    first.unmount();
    const second = render(<PartyFace who={renamedChen} size={32} />);
    const hue2 = second.container.querySelector<HTMLElement>('[data-contact-avatar]')?.style.getPropertyValue('--bot-hue');
    second.unmount();
    expect(hue1).toBe(hue2);
    expect(contactAddressHue(chen.address)).not.toBe(contactAddressHue(otherChen.address));
  });

  it('shows plain preview text without Markdown marks when a letter is folded, and full Markdown when opened', () => {
    const first = letter(false, island, {
      id: 'md-folded',
      text: '## `#6925`\n\n**定了**，明早十点见。',
      preview: '#6925 定了，明早十点见。',
    });
    const newest = letter(true, island, { id: 'md-newest', text: '收到。' });
    const thread = strange([first, newest], { box: 'all', reason: null, deleteOn: null });
    const { rerender } = render(view(thread, { open: new Set([newest.id]) }));
    const head = document.querySelector<HTMLElement>(`[data-letter-head="${first.id}"]`)!;
    expect(head.textContent).toContain('#6925 定了，明早十点见。');
    expect(head.textContent).not.toContain('**');
    expect(head.textContent).not.toContain('`#6925`');

    rerender(view(thread, { open: new Set([first.id, newest.id]) }));
    const body = document.querySelector<HTMLElement>(`[data-letter="${first.id}"] [data-letter-body]`)!;
    expect(body.querySelector('strong')?.textContent).toBe('定了');
    expect(body.querySelector('code')?.textContent).toBe('#6925');
  });

  it('uses Show all (not a line count) for clamped Markdown cards, provides a recipient copy button, and sizes the popover copy button to 44px', async () => {
    const longMd = Array.from({ length: 16 }, (_, i) => `- item ${i + 1}`).join('\n');
    const waitingAvibe = letter(true, shu, { state: 'asks', text: longMd });
    render(<SendLetterCard letter={waitingAvibe} partner={partner} subject="Long" now={NOW} inContacts={false} />);
    expect(document.querySelector('[data-letter-whole]')?.textContent).toBe('展开全文');
    expect(document.querySelector('[data-letter-recipient-copy]')).not.toBeNull();

    // Popover copy button has 44px (size-11) hit target.
    cleanup();
    render(view(strange([letter(false, zhou)])));
    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-letter-face="popover"]')!);
    const popCopy = await waitFor(() => document.querySelector<HTMLButtonElement>('[data-popover-copy]')!);
    expect(popCopy.className).toContain('size-11');
  });

  it('preserves ZWJ emoji joiners through ThreadView for Avibe Markdown letters (open and folded) while stripping RLO, and keeps horizontal scroll fallback when expanded', () => {
    const foldedMsg = letter(false, island, { id: 'zwj-folded', text: '👩‍💻 folded \u202ebad' });
    const msg = letter(false, island, { id: 'zwj-md', text: '👩‍💻 ok \u202ebad', html: '<p><strong>must be ignored on Avibe mail</strong></p>' });
    render(view(strange([foldedMsg, msg], { box: 'all', reason: null, deleteOn: null }), { open: new Set([msg.id]) }));
    const foldedHead = document.querySelector<HTMLElement>(`[data-letter-head="${foldedMsg.id}"]`)!;
    expect(foldedHead.textContent).toContain('👩‍💻');
    expect(foldedHead.textContent).not.toContain('\u202e');
    const body = document.querySelector<HTMLElement>('[data-letter-markdown]')!;
    expect(body.getAttribute('data-letter-html')).toBeNull();
    expect(body.textContent).toContain('👩‍💻');
    expect(body.textContent).toContain('ok bad');
    expect(body.textContent).not.toContain('\u202e');
    expect(body.textContent).not.toContain('must be ignored');
    expect(body.className).toContain('overflow-x-auto');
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
    const inner = body.querySelector<HTMLElement>('[data-untrusted-markdown]');
    expect(body.getAttribute('data-letter-html')).toBe('ok');
    expect(inner).not.toBeNull();
    // text-sm stays on the outer wrapper while vr-markdown--inherit-size sits inside so formatted mail renders at 14px, not 16px.
    expect(body.className).toContain('text-sm');
    expect(body.className).not.toContain('vr-markdown--inherit-size');
    expect(inner?.className).toContain('vr-markdown--inherit-size');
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
    const folded = document.querySelector<HTMLElement>(`[data-letter-head="${older.id}"]`)!;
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
