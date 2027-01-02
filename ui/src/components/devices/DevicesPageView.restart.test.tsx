/** @vitest-environment jsdom */

import { cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it } from 'vitest';

import i18n from '../../i18n';
import { SERVICE_RUNTIME_RESTART_PATH } from '../../lib/restartAvibeSentence';
import { DevicesPageView } from './DevicesPageView';
import type { Device, Reach } from './types';
import { devicesFromWire } from './wire';

// A quiet home left unmoved at its start: one line above the add-a-device steps says to restart once.
// Nothing else on a home changes (a bare not-ready, or device data that waits, never sets the flag).

const on: Reach = { state: 'on', host: 'max-app.avibe.bot', tunnel: 'up', ms: 120 };
const macbook: Device = { id: 'host', group: 'mine', kind: 'host', name: 'MacBook', client: { kind: 'runtime' }, self: true, functions: [] };

afterEach(cleanup);

describe('DevicesPageView · restart once to link a phone', () => {
  it('shows the sentence first, above the code and the steps, in zh and en, only when the instance says so', async () => {
    for (const [lang, sentence] of [['zh', '重启一次 Avibe，手机功能就能用了。'], ['en', 'Restart Avibe once to use phone features.']] as const) {
      await i18n.changeLanguage(lang);
      const { unmount } = render(<DevicesPageView reach={on} devices={[macbook]} deviceChannelRestart />);
      const line = screen.getByText(sentence);
      const code = document.querySelector('[data-testid="add-device-code"]');
      const steps = document.querySelector('ol');
      for (const later of [code, steps]) {
        expect(later && (line.compareDocumentPosition(later) & Node.DOCUMENT_POSITION_FOLLOWING)).toBeTruthy();
      }
      expect(line.previousElementSibling?.getAttribute('role')).toBe('radiogroup'); // right after the tabs, before everything else
      unmount();
      render(<DevicesPageView reach={on} devices={[macbook]} />);
      expect(screen.queryByText(sentence)).toBeNull();
      cleanup();
    }
  });

  it('says it only on the iPhone steps: an Android phone or another computer links no device', async () => {
    await i18n.changeLanguage('en');
    const sentence = 'Restart Avibe once to use phone features.';
    for (const add of ['android', 'computer'] as const) {
      render(<DevicesPageView reach={on} devices={[macbook]} deviceChannelRestart add={add} />);
      expect(screen.queryByText(sentence)).toBeNull();
      cleanup();
    }
    render(<DevicesPageView reach={on} devices={[macbook]} deviceChannelRestart add="iphone" />);
    expect(screen.getByText(sentence)).toBeTruthy();
  });

  it('reads the flag from the wire only when it is exactly true', () => {
    expect(devicesFromWire({ mine: [], device_channel_restart: true }).deviceChannelRestart).toBe(true);
    for (const value of [false, 1, 'true', null, undefined]) {
      expect(devicesFromWire({ mine: [], device_channel_restart: value })).not.toHaveProperty('deviceChannelRestart');
    }
  });

  it('links the restart phrase to Settings > Service for owners only, and leaves low-space, Windows-unavailable, and older servers plain', async () => {
    for (const [lang, sentence, label] of [
      ['zh', '重启一次 Avibe，手机功能就能用了。', '重启一次 Avibe'],
      ['en', 'Restart Avibe once to use phone features.', 'Restart Avibe once'],
    ] as const) {
      await i18n.changeLanguage(lang);

      // 1. AddDevice iPhone precondition (deviceChannelRestart): owner gets the link; member stays plain.
      const { unmount: u1 } = render(
        <MemoryRouter>
          <DevicesPageView reach={on} devices={[macbook]} deviceChannelRestart viewer="owner" />
        </MemoryRouter>,
      );
      const addLink = screen.getByRole('link', { name: label });
      expect(addLink.getAttribute('href')).toBe(SERVICE_RUNTIME_RESTART_PATH);
      expect(addLink.closest('p')?.textContent).toBe(sentence);
      u1();

      const { unmount: u2 } = render(
        <MemoryRouter>
          <DevicesPageView reach={on} devices={[macbook]} deviceChannelRestart viewer="member" />
        </MemoryRouter>,
      );
      expect(screen.queryByRole('link', { name: label })).toBeNull();
      expect(screen.getByText(sentence)).toBeTruthy();
      u2();

      // 2. Settings > Devices waiting notice with key === 'device.storageWaiting': owner gets the link; member stays plain.
      const { unmount: u3 } = render(
        <MemoryRouter>
          <DevicesPageView
            reach={on}
            devices={[macbook]}
            viewer="owner"
            deviceStorage={{ state: 'waiting', next: sentence, key: 'device.storageWaiting' }}
          />
        </MemoryRouter>,
      );
      const noticeLink = screen.getByRole('link', { name: label });
      expect(noticeLink.getAttribute('href')).toBe(SERVICE_RUNTIME_RESTART_PATH);
      expect(noticeLink.closest('div')?.textContent).toBe(sentence);
      u3();

      const { unmount: u4 } = render(
        <MemoryRouter>
          <DevicesPageView
            reach={on}
            devices={[macbook]}
            viewer="member"
            deviceStorage={{ state: 'waiting', next: sentence, key: 'device.storageWaiting' }}
          />
        </MemoryRouter>,
      );
      expect(screen.queryByRole('link', { name: label })).toBeNull();
      u4();
    }

    // 3. Non-linked waiting states stay plain even for owners: older server (no key), low_space, Windows unavailable.
    await i18n.changeLanguage('zh');
    for (const deviceStorage of [
      { state: 'waiting' as const, next: '重启一次 Avibe，手机功能就能用了。' },
      { state: 'waiting' as const, next: '磁盘空间不足，手机功能暂时不可用。腾出空间后重启一次 Avibe。', key: 'device.storageLowSpace' },
      { state: 'waiting' as const, next: 'iPhone 上的闹钟、提醒和健康，在 Windows 上暂时还用不了，正在修。打开 Avibe、聊天都不受影响。', key: 'device.storageWindowsUnavailable' },
    ]) {
      const { unmount } = render(
        <MemoryRouter>
          <DevicesPageView reach={on} devices={[macbook]} viewer="owner" deviceStorage={deviceStorage} />
        </MemoryRouter>,
      );
      expect(screen.queryByRole('link')).toBeNull();
      unmount();
    }
  });
});
