/** @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '../../i18n';
import { said } from './testText';
import { UnbindConfirm } from './UnbindViews';

// ui/design: settings/devices-unbind/confirm*
const host = 'max-app.avibe.bot';
const base = { healthConnected: true, releaseAt: '2026-12-25T00:00:00.000Z', computer: 'Max 的 MacBook Pro' };

beforeEach(async () => { await i18n.changeLanguage('zh'); });
afterEach(cleanup);

describe('UnbindConfirm', () => {
  it('at the computer says 「这台电脑」, and the way back is 「开启远程访问」', () => {
    render(<UnbindConfirm host={host} confirm={{ ...base, remote: false }} />);
    const text = screen.getByRole('dialog').textContent ?? '';
    expect(text).toContain('这台电脑上已同步的健康数据会清掉');
    expect(text).toContain('这台电脑上的工作区和对话都留着。');
    expect(text).toContain('别人对这个 Avibe 的访问权限、已配对的手机连接和推送都会删掉，不能复原。从聊天软件里找它的人不受影响。');
    expect(text).toContain('以后要再用，按「开启远程访问」。');
    expect(text).not.toContain('Max 的 MacBook Pro');
    expect(screen.getByText(said('max-app.avibe.bot 给你留到 12月25日，这期间只有你能拿回来。之后，它可能会通到别人那里。'))).toBeTruthy();
    expect(text).toContain('看过的对话还留在其他设备的浏览器里。担心的话，先在那些设备上退出登录。');
  });

  it('from another device names the computer, never 「这台电脑」 or 「那台电脑」', () => {
    render(<UnbindConfirm host={host} confirm={{ ...base, remote: true }} />);
    const text = screen.getByRole('dialog').textContent ?? '';
    expect(text).toContain('Max 的 MacBook Pro 上已同步的健康数据会清掉');
    expect(text).toContain('Max 的 MacBook Pro 上的工作区和对话都留着。');
    expect(text).toContain('你现在用的这台设备会马上断开。要再开启，得在 Max 的 MacBook Pro 上按「开启远程访问」。');
    expect(text).toContain('max-app.avibe.bot 给你留到 12月25日，这期间只有你能拿回来。之后，它可能会通到别人那里。');
    expect(text).toContain('看过的对话还留在其他设备的浏览器里。担心的话，先在那些设备上退出登录。');
    expect(text).not.toContain('这台电脑');
    expect(text).not.toContain('这台或');
    expect(text).not.toContain('那台电脑');
  });

  it('says nothing about Health where none was synced, and uses the undated sentence without a day', () => {
    render(<UnbindConfirm host={host} confirm={{ ...base, remote: false, healthConnected: false, releaseAt: undefined, holdDays: 30 }} />);
    const text = screen.getByRole('dialog').textContent ?? '';
    expect(text).not.toContain('健康');
    expect(text).toContain('max-app.avibe.bot 先给你留一段时间，这期间只有你能拿回来。之后，它可能会通到别人那里。');
    expect(text).not.toContain('30 天');
  });

  it('from another device without the computer\'s name says the computer running Avibe', () => {
    render(<UnbindConfirm host={host} confirm={{ ...base, remote: true, computer: undefined }} />);
    const text = screen.getByRole('dialog').textContent ?? '';
    expect(text).toContain('运行 Avibe 的那台电脑上已同步的健康数据会清掉');
    expect(text).toContain('运行 Avibe 的那台电脑上的工作区和对话都留着。');
    expect(text).toContain('要再开启，得在运行 Avibe 的那台电脑上按「开启远程访问」。');
    expect(text).toContain('max-app.avibe.bot 给你留到 12月25日，这期间只有你能拿回来。之后，它可能会通到别人那里。');
    expect(text).not.toContain('这台电脑');
  });

  it('once pressed, cannot be cancelled or closed', () => {
    const onCancel = vi.fn();
    render(<UnbindConfirm host={host} confirm={{ ...base, remote: false, busy: true }} onCancel={onCancel} />);
    expect((screen.getByRole('button', { name: '取消' }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
    expect(onCancel).not.toHaveBeenCalled();
    expect(screen.getByRole('dialog')).toBeTruthy();
  });

  it('says mailboxes close and letters stay only when an open mailbox is present, naming the computer from afar', async () => {
    // Omitted / false: nothing about mailboxes or friends.
    const { unmount } = render(<UnbindConfirm host={host} confirm={{ ...base, remote: false }} />);
    expect(screen.getByRole('dialog').textContent ?? '').not.toContain('邮箱');
    unmount();

    // At the computer (zh).
    const atComputer = render(<UnbindConfirm host={host} confirm={{ ...base, remote: false, hasOpenMailbox: true }} />);
    expect(screen.getByRole('dialog').textContent ?? '').toContain('邮箱会全部关掉，联系人要重新加。还在路上的信可能会丢，已经在这台电脑上的都留着。');
    atComputer.unmount();

    // From another device, named computer (zh).
    const remoteNamed = render(<UnbindConfirm host={host} confirm={{ ...base, remote: true, hasOpenMailbox: true }} />);
    const namedText = screen.getByRole('dialog').textContent ?? '';
    expect(namedText).toContain('邮箱会全部关掉，联系人要重新加。还在路上的信可能会丢，已经在 Max 的 MacBook Pro 上的都留着。');
    expect(namedText).not.toContain('这台电脑');
    remoteNamed.unmount();

    // From another device, unnamed computer (zh — no stray spaces around Chinese fallback).
    const remoteUnnamed = render(<UnbindConfirm host={host} confirm={{ ...base, remote: true, computer: undefined, hasOpenMailbox: true }} />);
    expect(screen.getByRole('dialog').textContent ?? '').toContain('邮箱会全部关掉，联系人要重新加。还在路上的信可能会丢，已经在运行 Avibe 的那台电脑上的都留着。');
    remoteUnnamed.unmount();

    // English copy at the computer and from afar.
    await i18n.changeLanguage('en');
    const enLocal = render(<UnbindConfirm host={host} confirm={{ ...base, remote: false, hasOpenMailbox: true }} />);
    const enLocalText = screen.getByRole('dialog').textContent ?? '';
    expect(enLocalText).toContain("Other people's access to this Avibe, paired phone connections and notifications are removed and cannot be restored. People who write to it from a chat app still can.");
    expect(enLocalText).toContain('Every mailbox closes, and contacts have to be added again. Letters still on their way may be lost; those already on this computer stay.');
    enLocal.unmount();

    const enRemote = render(<UnbindConfirm host={host} confirm={{ ...base, remote: true, computer: 'Studio Mac', hasOpenMailbox: true }} />);
    expect(screen.getByRole('dialog').textContent ?? '').toContain('Every mailbox closes, and contacts have to be added again. Letters still on their way may be lost; those already on Studio Mac stay.');
    enRemote.unmount();
  });
});

describe('RebindDialogs · binding as a new computer, once pressed', () => {
  it('cannot be cancelled or closed, the delete-first one and the local-only one alike', async () => {
    const { RebindDialogs } = await import('./RebindViews');
    const state = { state: 'asNewOffered', reason: 'predecessor_unrecoverable' } as const;
    for (const dialog of [
      { kind: 'asNewCloud', healthConnected: true, holdDays: 30 } as const,
      { kind: 'asNewLocal', healthConnected: true } as const,
    ]) {
      const onRebindClose = vi.fn();
      const { unmount } = render(<RebindDialogs dialog={dialog} state={state} host={host} busy actions={{ onRebindClose }} />);
      expect((screen.getByRole('button', { name: '取消' }) as HTMLButtonElement).disabled).toBe(true);
      fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
      expect(onRebindClose).not.toHaveBeenCalled();
      unmount();
    }
  });

  it('shows the open-mailbox line on both asNewCloud and asNewLocal when hasOpenMailbox is true', async () => {
    const { RebindDialogs } = await import('./RebindViews');
    const state = { state: 'asNewOffered', reason: 'predecessor_unrecoverable' } as const;
    for (const dialog of [
      { kind: 'asNewCloud', healthConnected: false, hasOpenMailbox: true, holdDays: 30 } as const,
      { kind: 'asNewLocal', healthConnected: false, hasOpenMailbox: true } as const,
    ]) {
      const { unmount } = render(<RebindDialogs dialog={dialog} state={state} host={host} actions={{}} />);
      expect(screen.getByRole('dialog').textContent ?? '').toContain('邮箱会全部关掉，联系人要重新加。还在路上的信可能会丢，已经在这台电脑上的都留着。');
      unmount();
    }
    for (const dialog of [
      { kind: 'asNewCloud', healthConnected: false, hasOpenMailbox: false, holdDays: 30 } as const,
      { kind: 'asNewLocal', healthConnected: false, hasOpenMailbox: false } as const,
    ]) {
      const { unmount } = render(<RebindDialogs dialog={dialog} state={state} host={host} actions={{}} />);
      expect(screen.getByRole('dialog').textContent ?? '').not.toContain('邮箱');
      unmount();
    }
  });
});

describe('ConnectionPageView · 「解除绑定」 after it', () => {
  it('is not offered again once refused as not eligible, and puts the tunnel settings away while it needs repair', async () => {
    const { ConnectionPageView } = await import('./ConnectionPageView');
    const props = {
      load: 'ready' as const,
      connection: { settings: { transport_protocol: 'auto' as const, auto_recovery: true, optimization_profile: 'balanced' as const, edge_ip_version: 'auto' as const, edge_bind_address: '' }, interfaces: [], direct: 'ready' as const },
      tunnel: { state: 'up' as const, ms: 120 }, remote: false, host,
    };
    const { unmount } = render(<ConnectionPageView {...props} unbind={{ state: 'notChanged' }} />);
    expect(screen.queryByRole('button', { name: '解除绑定' })).toBeNull();
    expect(screen.getByText(said('没有解除绑定，什么都没变。'))).toBeTruthy();
    unmount();

    render(<ConnectionPageView {...props} unbind={{ state: 'needsRepair' }} />);
    expect(screen.queryByText('Cloudflare 隧道设置')).toBeNull();
    expect(screen.queryByRole('button', { name: /优化线路/ })).toBeNull();
    expect(screen.queryByRole('button', { name: '解除绑定' })).toBeNull();
  });
});
