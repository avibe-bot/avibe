/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { QuickReplies } from './QuickReplies';

function dispatchTouchClick(startTarget: Element, clickTarget: Element) {
  fireEvent.touchStart(startTarget);
  fireEvent.pointerDown(startTarget);
  fireEvent.touchEnd(startTarget);
  fireEvent.pointerUp(startTarget);
  // Real browser pointer/touch click carries detail >= 1.
  fireEvent(
    clickTarget,
    new MouseEvent('click', { bubbles: true, cancelable: true, detail: 1 }),
  );
}

describe('QuickReplies press-target guard', () => {
  afterEach(() => {
    cleanup();
  });

  it('ignores a pointer/touch click whose press began on ANOTHER button of the same message (no lock, no send)', () => {
    const onChoose = vi.fn(() => true);
    render(
      <QuickReplies
        messageId="m1"
        revision={1}
        options={['用浅色', '用深色']}
        onChoose={onChoose}
      />,
    );
    const btnA = screen.getByRole('button', { name: '用浅色' }) as HTMLButtonElement;
    const btnB = screen.getByRole('button', { name: '用深色' }) as HTMLButtonElement;

    dispatchTouchClick(btnA, btnB);

    expect(onChoose).not.toHaveBeenCalled();
    expect(btnA.disabled).toBe(false);
    expect(btnB.disabled).toBe(false);
    expect(btnB.getAttribute('aria-pressed')).toBe('false');
  });

  it('ignores a pointer/touch click whose press began on ANOTHER message (even with identical button words)', () => {
    const onChoose1 = vi.fn(() => true);
    const onChoose2 = vi.fn(() => true);
    render(
      <div>
        <div data-testid="empty-space">背景</div>
        <QuickReplies messageId="m1" revision={null} options={['确认']} onChoose={onChoose1} />
        <QuickReplies messageId="m2" revision={null} options={['确认']} onChoose={onChoose2} />
      </div>,
    );
    const [btn1, btn2] = screen.getAllByRole('button', { name: '确认' }) as HTMLButtonElement[];

    // Press began on m1's button, lifted on m2's button (rows shifted up under resting finger).
    dispatchTouchClick(btn1, btn2);
    expect(onChoose1).not.toHaveBeenCalled();
    expect(onChoose2).not.toHaveBeenCalled();
    expect(btn2.disabled).toBe(false);

    // Press began on non-button background, lifted on m2's button.
    dispatchTouchClick(screen.getByTestId('empty-space'), btn2);
    expect(onChoose2).not.toHaveBeenCalled();
    expect(btn2.disabled).toBe(false);
  });

  it('ignores a pointer/touch click whose press began at ANOTHER revision of the same message (finger held across swap)', () => {
    const onChoose = vi.fn(() => true);
    const view = render(
      <QuickReplies
        messageId="m1"
        revision={1}
        options={['同意', '取消']}
        onChoose={onChoose}
      />,
    );
    const btnRev1 = screen.getByRole('button', { name: '同意' }) as HTMLButtonElement;

    // Finger goes down on rev 1 BEFORE the swap.
    fireEvent.touchStart(btnRev1);
    fireEvent.pointerDown(btnRev1);

    // Live rewrite bumps revision to 2 with identical button text, holds, then unlocks.
    view.rerender(
      <QuickReplies
        messageId="m1"
        revision={2}
        held
        options={['同意', '取消']}
        onChoose={onChoose}
      />,
    );
    view.rerender(
      <QuickReplies
        messageId="m1"
        revision={2}
        held={false}
        options={['同意', '取消']}
        onChoose={onChoose}
      />,
    );

    const btnRev2 = screen.getByRole('button', { name: '同意' }) as HTMLButtonElement;
    // Finger lifts after the hold -> Chromium dispatches click (detail: 1) on the rev-2 button.
    fireEvent.touchEnd(btnRev2);
    fireEvent.pointerUp(btnRev2);
    fireEvent(btnRev2, new MouseEvent('click', { bubbles: true, cancelable: true, detail: 1 }));

    expect(onChoose).not.toHaveBeenCalled();
    expect(btnRev2.disabled).toBe(false);
    expect(btnRev2.getAttribute('aria-pressed')).toBe('false');
  });

  it('allows keyboard activation (Enter) even after a prior pointer press elsewhere', async () => {
    const user = userEvent.setup();
    const onChoose = vi.fn(() => true);
    render(
      <div>
        <div data-testid="other">其他区域</div>
        <QuickReplies messageId="m1" revision={2} options={['继续']} onChoose={onChoose} />
      </div>,
    );
    // Simulate a recent pointer press elsewhere.
    fireEvent.pointerDown(screen.getByTestId('other'));
    fireEvent.pointerUp(screen.getByTestId('other'));

    const btn = screen.getByRole('button', { name: '继续' }) as HTMLButtonElement;
    btn.focus();
    await user.keyboard('{Enter}');

    expect(onChoose).toHaveBeenCalledExactlyOnceWith('继续');
    expect(btn.disabled).toBe(true);
  });

  it('allows script / assistive clicks without a pointer (detail === 0) and genuine same-button taps', () => {
    const onChoose1 = vi.fn(() => true);
    const onChoose2 = vi.fn(() => true);
    render(
      <div>
        <div data-testid="outside">外面</div>
        <QuickReplies messageId="m1" revision={1} options={['脚本点击']} onChoose={onChoose1} />
        <QuickReplies messageId="m2" revision={1} options={['正常点击']} onChoose={onChoose2} />
      </div>,
    );
    // Even after a recent pointer press elsewhere, an assistive/script click (detail === 0) works.
    fireEvent.pointerDown(screen.getByTestId('outside'));
    fireEvent.pointerUp(screen.getByTestId('outside'));

    const scriptBtn = screen.getByRole('button', { name: '脚本点击' }) as HTMLButtonElement;
    scriptBtn.click();
    expect(onChoose1).toHaveBeenCalledExactlyOnceWith('脚本点击');

    // Genuine touch/pointer tap starting and ending on the same button of the same message & revision works.
    const realBtn = screen.getByRole('button', { name: '正常点击' }) as HTMLButtonElement;
    dispatchTouchClick(realBtn, realBtn);
    expect(onChoose2).toHaveBeenCalledExactlyOnceWith('正常点击');
    expect(realBtn.disabled).toBe(true);
  });
});
