// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { act, cleanup, render } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({
  theme: 'dark' as 'light' | 'dark',
  language: 'en-US',
}));

vi.mock('../context/ThemeContext', () => ({
  useTheme: () => ({ resolvedTheme: state.theme }),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ i18n: { language: state.language } }),
}));

import { VaultSandboxAppearanceBridge } from './VaultSandboxAppearanceBridge';
import {
  getVaultSandboxAppearance,
  registerVaultSandboxAppearanceSink,
  type VaultSandboxAppearance,
} from '../lib/vaultSandboxAppearance';

afterEach(() => {
  cleanup();
  state.theme = 'dark';
  state.language = 'en-US';
});

describe('VaultSandboxAppearanceBridge', () => {
  it('does not statically import vaultSandboxClient or crypto dependencies into first load', () => {
    const source = readFileSync(resolve(__dirname, 'VaultSandboxAppearanceBridge.tsx'), 'utf8');
    expect(source).not.toContain('vaultSandboxClient');
    expect(source).not.toContain('@noble/');
  });

  it('updates shared appearance state and forwards changes to lazily registered sinks only while registered', () => {
    const received: VaultSandboxAppearance[] = [];
    const unregister = registerVaultSandboxAppearanceSink((appearance) => {
      received.push(appearance);
    });

    const { rerender } = render(<VaultSandboxAppearanceBridge />);
    expect(getVaultSandboxAppearance()).toEqual({ locale: 'en', theme: 'dark' });
    expect(received).toEqual([{ locale: 'en', theme: 'dark' }]);

    state.theme = 'light';
    state.language = 'zh-CN';
    act(() => {
      rerender(<VaultSandboxAppearanceBridge />);
    });
    expect(getVaultSandboxAppearance()).toEqual({ locale: 'zh', theme: 'light' });
    expect(received).toEqual([
      { locale: 'en', theme: 'dark' },
      { locale: 'zh', theme: 'light' },
    ]);

    unregister();
    state.theme = 'dark';
    act(() => {
      rerender(<VaultSandboxAppearanceBridge />);
    });
    expect(getVaultSandboxAppearance()).toEqual({ locale: 'zh', theme: 'dark' });
    expect(received).toHaveLength(2);
  });
});
