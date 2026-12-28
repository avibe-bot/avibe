/** @vitest-environment jsdom */
// One thread, open. What it must hold: a sentence above the letters is true in every state, a long thread is
// one screen, the answer to a tap stands where the finger is, nobody proved a name gets nothing of that name, and a
// letter of ours that waits offers each thing once and hands his answer over as he left it.
import { cleanup, fireEvent, render, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';

import { ThreadView, type ThreadViewProps } from './ThreadView';
import type { MailLetter, MailParty, MailThread } from './threadsModel';

const NOW = Date.parse('2026-11-01T08:00:00Z');
const partner = { bot: 'main', name: 'Vibey', address: 'vibey@home.example' };
const zhou: MailParty = { kind: 'address', name: '周琪', address: 'zhouqi@night.example', proven: true };
const notLi: MailParty = { kind: 'address', name: null, address: 'li@acme.example', proven: false, known: '李工' };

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

describe('a mail thread, open', () => {
  beforeEach(() => i18n.changeLanguage('zh'));
  afterEach(cleanup);

  it('says that the partner was not woken, and the day of deletion, only until our partner has written in it', () => {
    render(view(strange([letter(false, zhou)])));
    expect(status()).toContain('没有叫醒Vibey');
    expect(status()).toContain('自动删除');
    cleanup();
    render(view(strange([letter(false, zhou), letter(true, zhou, { state: 'asks' })])));
    expect(status()).toBe('不在通讯录里');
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

  it('hands his answer over with the signature as he left it, and the words above follow', () => {
    const onDecide = vi.fn();
    const waiting = letter(true, zhou, { state: 'asks', text: '照片收到了。', signature: 'Vibey, an AI partner' });
    render(view(strange([letter(false, zhou), waiting]), { onDecide }));
    const body = () => [...document.querySelectorAll('[data-letter-body]')].pop()?.textContent ?? '';
    expect(body()).toContain('Vibey, an AI partner');
    fireEvent.click(document.querySelector<HTMLElement>('[data-send-signature] button')!);
    expect(body()).toBe('照片收到了。');
    fireEvent.click(document.querySelector<HTMLElement>('[data-send="send"]')!);
    expect(onDecide).toHaveBeenCalledWith(waiting.id, 'send', false);
  });

  it('offers talking to the partner about a letter of ours too, but not about one that still waits for his answer', () => {
    const onTalk = vi.fn();
    render(view(strange([letter(false, zhou), letter(true, zhou, { state: 'sent' })], { box: 'all', reason: null, deleteOn: null }), { onTalk }));
    expect(document.querySelectorAll('[data-letter-talk]')).toHaveLength(1);
    cleanup();
    render(view(strange([letter(false, zhou), letter(true, zhou, { state: 'asks' })], { box: 'all', reason: null, deleteOn: null }), { onTalk }));
    expect(document.querySelectorAll('[data-letter-talk]')).toHaveLength(0);
  });
});
