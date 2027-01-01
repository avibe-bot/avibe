// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '../../i18n';
import { announceDevicesWaiting } from '../../lib/devicesWaiting';
import { Dialog, DialogContent, DialogTitle } from '../ui/dialog';
import { DevicesApiError } from './api';
import { NO_ANSWER_MS } from './NewDevice';
import { NewDeviceAsk } from './NewDeviceAsk';
import type { Device } from './types';

const api = vi.hoisted(() => ({ waiting: vi.fn(), answerWaiting: vi.fn() }));
vi.mock('./api', async (original) => ({ ...await original<typeof import('./api')>(), devicesApi: api }));

const knock = (id: string, more: Partial<Device> = {}): Device => ({
  id, group: 'mine', kind: 'browser', name: `Safari ${id}`, client: { kind: 'browser' }, functions: [], account: 'max@example.test',
  record: { at: new Date().toISOString(), country: 'CN', ip: '203.0.113.24', seen: 'tunnel' }, waiting: { until: new Date(Date.now() + 86_400_000).toISOString() }, ...more,
});
let list: Device[];
const card = () => document.querySelector('[data-knock-card]');
/** The finger that was on its way to something else is gone. */
const settled = () => act(async () => { await new Promise((done) => setTimeout(done, NO_ANSWER_MS + 30)); });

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
    await settled();
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fireEvent.click(screen.getByRole('button', { name: '是我' }));
    expect(await screen.findByText('已确认。')).toBeTruthy();
    expect(api.answerWaiting).toHaveBeenCalledWith('a', true);
    await act(async () => { await vi.advanceTimersByTimeAsync(2_700); });
    expect(card()).toBeNull();
  });

  it('comes also when the first answers to who waits are lost', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    api.waiting.mockRejectedValueOnce(new Error('busy')).mockRejectedValueOnce(new Error('busy'));
    render(<NewDeviceAsk />);
    await act(async () => { await vi.advanceTimersByTimeAsync(50); });
    await act(async () => { await vi.advanceTimersByTimeAsync(3_100); });
    expect([api.waiting.mock.calls.length, card()]).toEqual([2, null]);
    await act(async () => { await vi.advanceTimersByTimeAsync(6_100); });
    expect(card()).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(api.waiting).toHaveBeenCalledTimes(3);
  });

  it('asks a home that stays silent less and less often, and at once when it speaks', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    api.waiting.mockRejectedValue(new DevicesApiError(503, 'unavailable', {}));
    render(<NewDeviceAsk />);
    for (let second = 0; second < 600; second += 1) await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    expect(api.waiting.mock.calls.length).toBeLessThan(16);
    const before = api.waiting.mock.calls.length;
    await act(async () => { announceDevicesWaiting(); });
    expect(api.waiting).toHaveBeenCalledTimes(before + 1);
    await act(async () => { await vi.advanceTimersByTimeAsync(3_200); });
    expect(api.waiting).toHaveBeenCalledTimes(before + 2);
  });

  it('takes a refusal for an answer', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    api.waiting.mockRejectedValue(new DevicesApiError(403, 'device_access_forbidden', {}));
    render(<NewDeviceAsk />);
    await act(async () => { await vi.advanceTimersByTimeAsync(50); });
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect([api.waiting.mock.calls.length, card()]).toEqual([1, null]);
  });

  it('keeps what to do next after a no until it is put away', async () => {
    render(<NewDeviceAsk />);
    await screen.findByText('Safari a');
    await settled();
    fireEvent.click(screen.getByRole('button', { name: '不是我' }));
    expect(await screen.findByText('已拒绝。')).toBeTruthy();
    expect(screen.getByRole('link', { name: '账号安全' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '收起' }));
    expect(card()).toBeNull();
  });

  it('asks about another account by its name, one after the other', async () => {
    list = [knock('a', { group: 'others', account: 'sara@example.test' }), knock('b')];
    render(<NewDeviceAsk />);
    expect(await screen.findByText('sara@example.test 的一台新设备等你确认')).toBeTruthy();
    expect(screen.getByText('还有 1 台等你确认')).toBeTruthy();
    await settled();
    fireEvent.click(screen.getByRole('button', { name: '不允许' }));
    expect(await screen.findByText('已拒绝。')).toBeTruthy();
    expect(screen.queryByRole('link')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '收起' }));
    expect(await screen.findByText('Safari b')).toBeTruthy();
  });

  it('goes when somebody else has answered, and comes back for the next one only', async () => {
    render(<NewDeviceAsk />);
    await screen.findByText('Safari a');
    list = [];
    act(() => announceDevicesWaiting());
    await waitFor(() => expect(card()).toBeNull());
    list = [knock('c')];
    act(() => announceDevicesWaiting());
    fireEvent.click(await screen.findByRole('button', { name: '收起' }));
    act(() => announceDevicesWaiting());
    await waitFor(() => expect(api.waiting).toHaveBeenCalledTimes(4));
    expect(card()).toBeNull();
  });

  it('says when the answer did not go through, and can be asked again', async () => {
    api.answerWaiting.mockRejectedValueOnce(new Error('offline'));
    render(<NewDeviceAsk />);
    await screen.findByText('Safari a');
    await settled();
    fireEvent.click(screen.getByRole('button', { name: '是我' }));
    expect(await screen.findByRole('alert')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '是我' }));
    expect(await screen.findByText('已确认。')).toBeTruthy();
  });

  it('takes no answer from a finger that was already on its way, for the next device neither', async () => {
    // The clock stands still between the steps: on a busy machine finding the button alone may take longer than the card waits.
    vi.useFakeTimers();
    const pass = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
    const press = () => fireEvent.click(screen.getByRole('button', { name: '是我' }));
    list = [knock('a'), knock('b')];
    render(<NewDeviceAsk />);
    await pass(0);
    press();
    await pass(NO_ANSWER_MS - 1);
    press();
    expect(api.answerWaiting).not.toHaveBeenCalled();
    await pass(1);
    list = [knock('b')];  // Answered elsewhere: the next one stands in the same place.
    act(() => announceDevicesWaiting());
    await pass(0);
    expect(screen.getByText('Safari b')).toBeTruthy();
    press();
    await pass(NO_ANSWER_MS - 1);
    press();
    expect(api.answerWaiting).not.toHaveBeenCalled();
    await pass(1);
    press();
    expect(api.answerWaiting).toHaveBeenCalledExactlyOnceWith('b', true);
    await pass(0);
  });

  it('is never for a moment ready for the next device because it was for the one before', async () => {
    list = [knock('a'), knock('b')];
    render(<NewDeviceAsk />);
    await screen.findByText('Safari a');
    await settled();
    // A finger that comes down in the very moment the next one stands there.
    const pressed = new Promise<void>((done) => {
      const seen = new MutationObserver(() => {
        if (!card()?.textContent?.includes('Safari b')) return;
        seen.disconnect();
        [...card()!.querySelectorAll('button')].find((each) => each.textContent === '是我')!.click();
        done();
      });
      seen.observe(document.body, { childList: true, subtree: true, characterData: true });
    });
    list = [knock('b')];
    announceDevicesWaiting();
    await pressed;
    expect(api.answerWaiting).not.toHaveBeenCalled();
    await act(async () => {});
  });

  it('begins to wait anew when he comes back to the page', async () => {
    vi.useFakeTimers();
    const pass = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
    const press = () => fireEvent.click(screen.getByRole('button', { name: '是我' }));
    const seen = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
    const look = (state: DocumentVisibilityState) => { seen.mockReturnValue(state); act(() => { document.dispatchEvent(new Event('visibilitychange')); }); };
    try {
      list = [knock('a'), knock('b')];
      render(<NewDeviceAsk />);
      await pass(NO_ANSWER_MS);
      look('hidden');
      list = [knock('b')];
      act(() => announceDevicesWaiting());
      await pass(0);
      expect(screen.getByText('Safari b')).toBeTruthy();
      await pass(60_000);
      look('visible');
      press();
      await pass(NO_ANSWER_MS - 1);
      press();
      expect(api.answerWaiting).not.toHaveBeenCalled();
      await pass(1);
      press();
      expect(api.answerWaiting).toHaveBeenCalledExactlyOnceWith('b', true);
      await pass(0);
    } finally { seen.mockRestore(); }
  });

  it('says aloud that it is here and what became of it, and takes no focus', async () => {
    list = [knock('a', { group: 'others', account: 'sara@example.test' })];
    render(<><input aria-label="mine" /><NewDeviceAsk /></>);
    screen.getByLabelText('mine').focus();
    const line = screen.getByRole('status');
    await waitFor(() => expect(line.textContent).toBe('sara@example.test 的一台新设备等你确认 · Safari a'));
    expect(screen.getByRole('region').getAttribute('aria-label')).toBe('sara@example.test 的一台新设备等你确认');
    expect(document.activeElement).toBe(screen.getByLabelText('mine'));
    await settled();
    fireEvent.click(screen.getByRole('button', { name: '允许' }));
    await waitFor(() => expect(line.textContent).toBe('已允许。 · Safari a'));
  });

  it('leaves a dialog that is open under it open', async () => {
    const closed = vi.fn();
    render(<><Dialog open onOpenChange={closed}><DialogContent aria-describedby={undefined}><DialogTitle>mine</DialogTitle></DialogContent></Dialog><NewDeviceAsk /></>);
    await screen.findByText('Safari a');
    await settled();
    const yes = screen.getByText('是我');
    expect(yes.closest('[aria-hidden="true"]')).toBeNull();
    fireEvent.pointerDown(yes);
    fireEvent.click(yes);
    await waitFor(() => expect(api.answerWaiting).toHaveBeenCalled());
    await settled();
    expect(closed).not.toHaveBeenCalled();
    fireEvent.pointerDown(document.body);
    fireEvent.click(document.body);
    await waitFor(() => expect(closed, 'the page around it still closes it').toHaveBeenCalled());
  });
});
