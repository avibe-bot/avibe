/** @vitest-environment jsdom */

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import i18n from '../../i18n';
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
    for (const [lang, sentence] of [['zh', '重启一次 Avibe，就能连接手机了。'], ['en', 'Restart Avibe once, then you can link a phone.']] as const) {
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
    const sentence = 'Restart Avibe once, then you can link a phone.';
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
});
