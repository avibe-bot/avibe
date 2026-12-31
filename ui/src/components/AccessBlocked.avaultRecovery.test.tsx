/** @vitest-environment jsdom */

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '../i18n';
import en from '../i18n/en.json';
import zh from '../i18n/zh.json';
import { AccessBlocked } from './AccessBlocked';

describe('AccessBlocked · damaged remote-access binding', () => {
  const originalExecCommand = document.execCommand;
  const originalClipboard = navigator.clipboard;

  beforeEach(async () => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: vi.fn().mockResolvedValue(undefined) },
    });
    document.execCommand = vi.fn(() => true);
    await i18n.changeLanguage('zh');
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: originalClipboard,
    });
    document.execCommand = originalExecCommand;
  });

  it('renders damaged-binding copy in ZH and EN', async () => {
    const zhView = render(<AccessBlocked code="remote_access_credentials_corrupt" />);
    expect(screen.getByText(zh.accessBlocked.remoteCredentialsCorrupt.title)).toBeTruthy();
    expect(screen.getByText(zh.accessBlocked.remoteCredentialsCorrupt.body)).toBeTruthy();
    expect(screen.getByText(zh.accessBlocked.remoteCredentialsCorrupt.hint)).toBeTruthy();
    zhView.unmount();

    await i18n.changeLanguage('en');
    render(<AccessBlocked code="remote_access_credentials_corrupt" />);
    expect(screen.getByText(en.accessBlocked.remoteCredentialsCorrupt.title)).toBeTruthy();
    expect(screen.getByText(en.accessBlocked.remoteCredentialsCorrupt.body)).toBeTruthy();
    expect(screen.getByText(en.accessBlocked.remoteCredentialsCorrupt.hint)).toBeTruthy();
  });

  it.each([
    ['remote_access_credentials_corrupt', false],
    ['remote_access_host_mismatch', true],
  ])('shows the raw code only where the words do not give the reason: %s', (code, shown) => {
    const { container } = render(<AccessBlocked code={code} />);
    expect(container.textContent?.includes(code)).toBe(shown);
  });
});
