/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import i18n from '../../i18n';
import { UnreadDivider, UnreadJumpChip } from './ChatUnreadIndicator';

afterEach(async () => {
  cleanup();
  await i18n.changeLanguage('zh');
});

describe('ChatUnreadIndicator', () => {
  it('renders localized divider copy in zh and en without a capsule border or fill', async () => {
    await i18n.changeLanguage('zh');
    const { rerender } = render(<UnreadDivider />);
    const sepZh = screen.getByRole('separator', { name: '未读消息' });
    expect(sepZh.textContent).toContain('未读');
    const label = sepZh.querySelector('[data-unread-divider-label]');
    expect(label).not.toBeNull();
    expect(label?.className).not.toMatch(/\bborder\b|bg-mint-soft|rounded-full/);
    expect(label?.querySelector('.bg-mint')).not.toBeNull();
    expect(sepZh.querySelectorAll('span.h-px')).toHaveLength(2);

    await i18n.changeLanguage('en');
    rerender(<UnreadDivider />);
    const sepEn = screen.getByRole('separator', { name: 'Unread messages' });
    expect(sepEn.textContent).toContain('Unread');
  });

  it('formats jump chip counts with 99+ cap in zh and en and triggers onClick', async () => {
    const onClick = vi.fn();
    await i18n.changeLanguage('zh');
    const { rerender } = render(<UnreadJumpChip count={1} onClick={onClick} />);
    expect(screen.getByRole('button', { name: '1 条新消息' })).toBeTruthy();

    rerender(<UnreadJumpChip count={40} onClick={onClick} />);
    const btn40 = screen.getByRole('button', { name: '40 条新消息' });
    fireEvent.click(btn40);
    expect(onClick).toHaveBeenCalledTimes(1);

    rerender(<UnreadJumpChip count={99} onClick={onClick} />);
    expect(screen.getByRole('button', { name: '99 条新消息' })).toBeTruthy();

    rerender(<UnreadJumpChip count={100} onClick={onClick} />);
    expect(screen.getByRole('button', { name: '99+ 条新消息' })).toBeTruthy();

    await i18n.changeLanguage('en');
    rerender(<UnreadJumpChip count={1} onClick={onClick} />);
    expect(screen.getByRole('button', { name: '1 new message' })).toBeTruthy();

    rerender(<UnreadJumpChip count={40} onClick={onClick} />);
    expect(screen.getByRole('button', { name: '40 new messages' })).toBeTruthy();

    rerender(<UnreadJumpChip count={120} onClick={onClick} />);
    expect(screen.getByRole('button', { name: '99+ new messages' })).toBeTruthy();
  });
});
