// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '../../i18n';
import { announceDevicesWaiting } from '../../lib/devicesWaiting';
import { NewDeviceAsk } from './NewDeviceAsk';
import type { Device } from './types';

const api = vi.hoisted(() => ({ waiting: vi.fn(), answerWaiting: vi.fn() }));
vi.mock('./api', () => ({ devicesApi: api }));

const knock = (id: string, more: Partial<Device> = {}): Device => ({
  id, group: 'mine', kind: 'browser', name: `Safari ${id}`, client: { kind: 'browser' }, functions: [], account: 'max@example.test',
  record: { at: new Date().toISOString(), country: 'CN', ip: '203.0.113.24', seen: 'tunnel' }, waiting: { until: new Date(Date.now() + 86_400_000).toISOString() }, ...more,
});
let list: Device[];

describe('the question about a new device, on whatever page is open', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    list = [knock('a')];
    api.waiting.mockReset().mockImplementation(async () => list);
    api.answerWaiting.mockReset().mockImplementation(async (id: string, yes: boolean) => { list = list.filter((each) => each.id !== id); return yes ? 'yes' : 'no'; });
  });
  afterEach(() => { cleanup(); vi.useRealTimers(); });

  it('names the device and where it is, and a yes is said for a moment', async () => {
    render(<NewDeviceAsk />);
    expect(await screen.findByText('一台新设备等你确认')).toBeTruthy();
    expect(screen.getByText('中国 · 203.0.113.24')).toBeTruthy();
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fireEvent.click(screen.getByRole('button', { name: '是我' }));
    expect(await screen.findByText('已确认。')).toBeTruthy();
    expect(api.answerWaiting).toHaveBeenCalledWith('a', true);
    await act(async () => { await vi.advanceTimersByTimeAsync(2_700); });
    expect(screen.queryByRole('alertdialog')).toBeNull();
  });

  it('keeps what to do next after a no until it is put away', async () => {
    render(<NewDeviceAsk />);
    fireEvent.click(await screen.findByRole('button', { name: '不是我' }));
    expect(await screen.findByText('已拒绝。')).toBeTruthy();
    expect(screen.getByRole('link', { name: '账号安全' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '收起' }));
    expect(screen.queryByRole('alertdialog')).toBeNull();
  });

  it('asks about another account by its name, one after the other', async () => {
    list = [knock('a', { group: 'others', account: 'sara@example.test' }), knock('b')];
    render(<NewDeviceAsk />);
    expect(await screen.findByText('sara@example.test 的一台新设备等你确认')).toBeTruthy();
    expect(screen.getByText('还有 1 台等你确认')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '不允许' }));
    expect(await screen.findByText('已拒绝。')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '收起' }));
    expect(await screen.findByText('Safari b')).toBeTruthy();
  });

  it('goes when somebody else has answered, and comes back for the next one only', async () => {
    render(<NewDeviceAsk />);
    await screen.findByText('Safari a');
    list = [];
    act(() => announceDevicesWaiting());
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    list = [knock('c')];
    act(() => announceDevicesWaiting());
    fireEvent.click(await screen.findByRole('button', { name: '收起' }));
    act(() => announceDevicesWaiting());
    await waitFor(() => expect(api.waiting).toHaveBeenCalledTimes(4));
    expect(screen.queryByRole('alertdialog')).toBeNull();
  });

  it('says when the answer did not go through, and can be asked again', async () => {
    api.answerWaiting.mockRejectedValueOnce(new Error('offline'));
    render(<NewDeviceAsk />);
    fireEvent.click(await screen.findByRole('button', { name: '是我' }));
    expect(await screen.findByRole('alert')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '是我' }));
    expect(await screen.findByText('已确认。')).toBeTruthy();
  });
});
