// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { StrictMode } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { I18nextProvider } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';
import enJson from '@/i18n/en.json';
import zhJson from '@/i18n/zh.json';
import { ToastProvider } from '@/context/ToastProvider';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import type { DesktopTakeoverOutcome, DesktopTakeoverStatus } from '@/lib/desktopShell';
import { DesktopTakeoverHost } from './DesktopTakeoverHost';
import { DesktopTakeoverSetting } from '../settings/DesktopTakeoverSetting';

const LOCKED_MANIFEST_PATH = resolve(
  dirname(fileURLToPath(import.meta.url)),
  '../../../../tests/fixtures/desktop_i18n_locked_copy.json',
);

function loadLockedCopy(): Map<string, string> {
  const manifest = JSON.parse(readFileSync(LOCKED_MANIFEST_PATH, 'utf8')) as {
    entries: Array<{ id: string; expected: string }>;
  };
  return new Map(manifest.entries.map((entry) => [entry.id, entry.expected]));
}

function stubDesktopShell(invoke: (command: string, args?: Record<string, unknown>) => Promise<unknown>) {
  Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { value: true, configurable: true });
  Object.defineProperty(window, '__TAURI_INTERNALS__', { value: { invoke }, configurable: true });
}

const originalPlatformDescriptor = Object.getOwnPropertyDescriptor(Navigator.prototype, 'platform');
const originalUserAgentDescriptor = Object.getOwnPropertyDescriptor(Navigator.prototype, 'userAgent');
const originalUserAgentDataDescriptor = Object.getOwnPropertyDescriptor(navigator, 'userAgentData');

function stubNavigatorPlatform(config: {
  platform?: string;
  userAgent?: string;
  userAgentData?: { platform?: string } | undefined;
}) {
  Object.defineProperty(navigator, 'platform', { value: config.platform ?? '', configurable: true });
  Object.defineProperty(navigator, 'userAgent', { value: config.userAgent ?? '', configurable: true });
  Object.defineProperty(navigator, 'userAgentData', { value: config.userAgentData, configurable: true });
}

function restoreNavigatorPlatform() {
  if (originalPlatformDescriptor) {
    Object.defineProperty(navigator, 'platform', originalPlatformDescriptor);
  } else {
    delete (navigator as unknown as Record<string, unknown>).platform;
  }
  if (originalUserAgentDescriptor) {
    Object.defineProperty(navigator, 'userAgent', originalUserAgentDescriptor);
  } else {
    delete (navigator as unknown as Record<string, unknown>).userAgent;
  }
  if (originalUserAgentDataDescriptor) {
    Object.defineProperty(navigator, 'userAgentData', originalUserAgentDataDescriptor);
  } else {
    delete (navigator as unknown as Record<string, unknown>).userAgentData;
  }
}

const LOCAL_AUTH = {
  remote: false,
  instanceKind: 'personal' as const,
  instanceRole: 'owner' as const,
  capabilities: {
    can_chat: true,
    can_manage_instance: true,
    can_manage_members: true,
    can_manage_vaults: true,
    can_manage_devices: true,
  },
};

function renderHost(options: { remote?: boolean; strict?: boolean; withSetting?: boolean } = {}) {
  const auth = { ...LOCAL_AUTH, remote: Boolean(options.remote) };
  const tree = (
    <I18nextProvider i18n={i18n}>
      <ToastProvider>
        <InstanceAuthorizationContext.Provider value={auth}>
          <DesktopTakeoverHost />
          {options.withSetting && <DesktopTakeoverSetting />}
        </InstanceAuthorizationContext.Provider>
      </ToastProvider>
    </I18nextProvider>
  );
  return render(options.strict ? <StrictMode>{tree}</StrictMode> : tree);
}

beforeEach(async () => {
  await i18n.changeLanguage('zh');
});

afterEach(async () => {
  cleanup();
  restoreNavigatorPlatform();
  delete (window as { __AVIBE_DESKTOP_SHELL__?: true }).__AVIBE_DESKTOP_SHELL__;
  delete (window as { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__;
  await i18n.changeLanguage('en');
});

describe('CLI-to-Desktop Runtime take-over UI', () => {
  it('locked_zh_copy matches tests/fixtures/desktop_i18n_locked_copy.json verbatim', () => {
    const locked = loadLockedCopy();
    const dt = zhJson.desktopTakeover;
    const checks: Array<[string, string]> = [
      ['desktopTakeover.dialog.title.zh', dt.dialog.title],
      ['desktopTakeover.dialog.bodyFirst.zh', dt.dialog.bodyFirst],
      ['desktopTakeover.dialog.bodySecond.zh', dt.dialog.bodySecond],
      ['desktopTakeover.dialog.declineNote.zh', dt.dialog.declineNote],
      ['desktopTakeover.dialog.accept.zh', dt.dialog.accept],
      ['desktopTakeover.dialog.decline.zh', dt.dialog.decline],
      ['desktopTakeover.dialog.close.zh', dt.dialog.close],
      ['desktopTakeover.dialog.checking.zh', dt.dialog.checking],
      ['desktopTakeover.dialog.failedRestored.zh', dt.dialog.failedRestored],
      ['desktopTakeover.dialog.failedRestoredWindows.zh', dt.dialog.failedRestoredWindows],
      ['desktopTakeover.dialog.failedRestoredWindows.en', enJson.desktopTakeover.dialog.failedRestoredWindows],
      ['desktopTakeover.dialog.unrecoveredCli.zh', dt.dialog.unrecoveredCli],
      ['desktopTakeover.dialog.unrecoveredCli.en', enJson.desktopTakeover.dialog.unrecoveredCli],
      ['desktopTakeover.dialog.unrecoveredCliWindows.zh', dt.dialog.unrecoveredCliWindows],
      ['desktopTakeover.dialog.unrecoveredCliWindows.en', enJson.desktopTakeover.dialog.unrecoveredCliWindows],
      ['desktopTakeover.dialog.unrecoveredDesktop.zh', dt.dialog.unrecoveredDesktop],
      ['desktopTakeover.dialog.unrecoveredDesktopWindows.zh', dt.dialog.unrecoveredDesktopWindows],
      ['desktopTakeover.dialog.unrecoveredDesktopWindows.en', enJson.desktopTakeover.dialog.unrecoveredDesktopWindows],
      ['desktopTakeover.dialog.unrecoveredReinstall.zh', dt.dialog.unrecoveredReinstall],
      ['desktopTakeover.dialog.unrecoveredReinstall.en', enJson.desktopTakeover.dialog.unrecoveredReinstall],
      ['desktopTakeover.dialog.unrecoveredReinstallWindows.zh', dt.dialog.unrecoveredReinstallWindows],
      ['desktopTakeover.dialog.unrecoveredReinstallWindows.en', enJson.desktopTakeover.dialog.unrecoveredReinstallWindows],
      ['desktopTakeover.dialog.refused.databaseAhead.zh', dt.dialog.refused.databaseAhead],
      ['desktopTakeover.dialog.refused.newerRuntimeNoVersions.zh', dt.dialog.refused.newerRuntimeNoVersions],
      ['desktopTakeover.dialog.refused.versionCheckUnavailable.zh', dt.dialog.refused.versionCheckUnavailable],
      ['desktopTakeover.dialog.refused.databaseCheckUnavailable.zh', dt.dialog.refused.databaseCheckUnavailable],
      ['desktopTakeover.dialog.refused.unverifiedLauncher.zh', dt.dialog.refused.unverifiedLauncher],
      ['desktopTakeover.dialog.refused.bundledUnavailable.zh', dt.dialog.refused.bundledUnavailable],
      ['desktopTakeover.dialog.refused.targetChanged.zh', dt.dialog.refused.targetChanged],
      ['desktopTakeover.dialog.refused.pendingRecovery.zh', dt.dialog.refused.pendingRecovery],
      ['desktopTakeover.dialog.refused.pendingRecoveryWindows.zh', dt.dialog.refused.pendingRecoveryWindows],
      ['desktopTakeover.dialog.refused.pendingRecoveryWindows.en', enJson.desktopTakeover.dialog.refused.pendingRecoveryWindows],
      ['desktopTakeover.dialog.refused.generic.zh', dt.dialog.refused.generic],
      ['desktopTakeover.toast.finished.zh', dt.toast.finished],
      ['desktopTakeover.settings.title.zh', dt.settings.title],
      ['desktopTakeover.settings.description.zh', dt.settings.description],
      ['desktopTakeover.settings.action.zh', dt.settings.action],
      ['desktopTakeover.settings.managed.zh', dt.settings.managed],
      ['desktopTakeover.settings.managedDescription.zh', dt.settings.managedDescription],
      ['desktopTakeover.settings.reasons.newerRuntime.zh', dt.settings.reasons.newerRuntime],
      ['desktopTakeover.settings.reasons.databaseAhead.zh', dt.settings.reasons.databaseAhead],
      ['desktopTakeover.settings.reasons.pendingRecovery.zh', dt.settings.reasons.pendingRecovery],
      ['desktopTakeover.settings.reasons.pendingRecoveryWindows.zh', dt.settings.reasons.pendingRecoveryWindows],
      ['desktopTakeover.settings.reasons.pendingRecoveryWindows.en', enJson.desktopTakeover.settings.reasons.pendingRecoveryWindows],
      ['desktopTakeover.settings.reasons.versionCheckUnavailable.zh', dt.settings.reasons.versionCheckUnavailable],
      ['desktopTakeover.settings.reasons.databaseCheckUnavailable.zh', dt.settings.reasons.databaseCheckUnavailable],
      ['desktopTakeover.settings.reasons.unverifiedLauncher.zh', dt.settings.reasons.unverifiedLauncher],
      ['desktopTakeover.settings.reasons.generic.zh', dt.settings.reasons.generic],
    ];
    for (const [id, actual] of checks) {
      expect(locked.get(id), `missing locked entry ${id}`).toBeTruthy();
      expect(actual).toBe(locked.get(id));
    }
    expect(
      i18n.t('desktopTakeover.dialog.refused.newerRuntime', { runtimeVersion: '3.2.16', appVersion: '3.2.15' }),
    ).toBe(locked.get('desktopTakeover.dialog.refused.newerRuntime.zh'));
  });

  it('opens the first-time ask dialog without a close mark, blocks Escape, and persists decline', async () => {
    const locked = loadLockedCopy();
    const status: DesktopTakeoverStatus = {
      eligible: true,
      should_prompt: true,
      in_progress: false,
      managed_by_desktop: false,
    };
    const invoke = vi.fn(async (command: string) => {
      if (command === 'desktop_migration_status') return status;
      if (command === 'desktop_migration_dismiss') return null;
      throw new Error(`unexpected ${command}`);
    });
    stubDesktopShell(invoke);

    renderHost();

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(locked.get('desktopTakeover.dialog.title.zh')!)).toBeTruthy();
    expect(within(dialog).getByText(locked.get('desktopTakeover.dialog.declineNote.zh')!)).toBeTruthy();
    // Exact two named exits; Escape does not dismiss.
    const accept = within(dialog).getByRole('button', { name: locked.get('desktopTakeover.dialog.accept.zh')! });
    const decline = within(dialog).getByRole('button', { name: locked.get('desktopTakeover.dialog.decline.zh')! });
    expect(accept).toBeTruthy();
    expect(decline).toBeTruthy();

    fireEvent.keyDown(dialog, { key: 'Escape' });
    expect(screen.getByRole('dialog')).toBeTruthy();

    fireEvent.click(decline);
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(invoke).toHaveBeenCalledWith('desktop_migration_dismiss');
  });

  it('shows checking state on accept (disabled buttons + SR status) and replaces body in place on refusal', async () => {
    const locked = loadLockedCopy();
    let resolveStart!: (outcome: DesktopTakeoverOutcome) => void;
    const status: DesktopTakeoverStatus = {
      eligible: true,
      should_prompt: true,
      in_progress: false,
      managed_by_desktop: false,
    };
    const invoke = vi.fn((command: string) => {
      if (command === 'desktop_migration_status') return Promise.resolve(status);
      if (command === 'desktop_migration_start') {
        return new Promise<DesktopTakeoverOutcome>((resolve) => { resolveStart = resolve; });
      }
      if (command === 'desktop_migration_ack_outcome') return Promise.resolve(null);
      return Promise.reject(new Error(`unexpected ${command}`));
    });
    stubDesktopShell(invoke);

    renderHost();
    const dialog = await screen.findByRole('dialog');
    const accept = within(dialog).getByRole('button', { name: locked.get('desktopTakeover.dialog.accept.zh')! }) as HTMLButtonElement;
    const decline = within(dialog).getByRole('button', { name: locked.get('desktopTakeover.dialog.decline.zh')! }) as HTMLButtonElement;

    fireEvent.click(accept);
    expect(accept.disabled).toBe(true);
    expect(decline.disabled).toBe(true);
    expect(dialog.getAttribute('aria-busy')).toBe('true');
    // S2: focus stays inside the dialog container when both buttons disable.
    expect(dialog.contains(document.activeElement)).toBe(true);
    expect(document.activeElement).not.toBe(document.body);
    expect(within(dialog).getByRole('status').textContent).toBe(locked.get('desktopTakeover.dialog.checking.zh'));

    await act(async () => {
      resolveStart({ code: 'refused_database_ahead' });
    });

    expect(
      await within(dialog).findByText(locked.get('desktopTakeover.dialog.refused.databaseAhead.zh')!),
    ).toBeTruthy();

    const closeBtn = within(dialog).getAllByRole('button', { name: locked.get('desktopTakeover.dialog.close.zh')! })[0];
    fireEvent.click(closeBtn);
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('shows one completion toast and acknowledges last_outcome after reload even under StrictMode', async () => {
    const locked = loadLockedCopy();
    const status: DesktopTakeoverStatus = {
      eligible: false,
      should_prompt: false,
      in_progress: false,
      managed_by_desktop: true,
      last_outcome_id: 7,
      last_outcome: { code: 'succeeded', origin: 'http://127.0.0.1:5123' },
    };
    const invoke = vi.fn(async (command: string) => {
      if (command === 'desktop_migration_status') return status;
      if (command === 'desktop_migration_ack_outcome') return null;
      throw new Error(`unexpected ${command}`);
    });
    stubDesktopShell(invoke);

    renderHost({ strict: true });

    const toasts = await screen.findAllByText(locked.get('desktopTakeover.toast.finished.zh')!);
    expect(toasts).toHaveLength(1);
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(invoke).toHaveBeenCalledWith('desktop_migration_ack_outcome', { outcomeId: 7 });
  });

  it('shows the restored-failure dialog once after reload and acknowledges last_outcome', async () => {
    const locked = loadLockedCopy();
    const status: DesktopTakeoverStatus = {
      eligible: true,
      should_prompt: false,
      in_progress: false,
      managed_by_desktop: false,
      last_outcome_id: 9,
      last_outcome: { code: 'failed_restored', failed_step: 'start_bundled' },
    };
    const invoke = vi.fn(async (command: string) => {
      if (command === 'desktop_migration_status') return status;
      if (command === 'desktop_migration_ack_outcome') return null;
      throw new Error(`unexpected ${command}`);
    });
    stubDesktopShell(invoke);

    renderHost();

    const dialog = await screen.findByRole('dialog');
    expect(dialog.textContent).toContain('没能完成切换，已恢复为你原来的命令行版 Avibe');
    expect(dialog.textContent).toContain('「设置 › 常规」');
    expect(invoke).toHaveBeenCalledWith('desktop_migration_ack_outcome', { outcomeId: 9 });
    const closeBtn = within(dialog).getAllByRole('button', { name: locked.get('desktopTakeover.dialog.close.zh')! })[0];
    fireEvent.click(closeBtn);
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('never opens a dialog and hides the Settings row completely on Windows (unsupported_platform)', async () => {
    const status: DesktopTakeoverStatus = {
      eligible: false,
      should_prompt: false,
      in_progress: false,
      managed_by_desktop: false,
      refusal_code: 'unsupported_platform',
    };
    const invoke = vi.fn(async (command: string) => {
      if (command === 'desktop_migration_status') return status;
      throw new Error(`unexpected ${command}`);
    });
    stubDesktopShell(invoke);

    await act(async () => {
      renderHost({ withSetting: true });
    });

    expect(invoke).toHaveBeenCalledWith('desktop_migration_status');
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.queryByText(zhJson.desktopTakeover.settings.title)).toBeNull();
  });

  it('is completely absent on Web browsers and remote instances', async () => {
    const invoke = vi.fn();
    Object.defineProperty(window, '__TAURI_INTERNALS__', { value: { invoke }, configurable: true });
    await act(async () => {
      renderHost({ withSetting: true });
    });
    expect(invoke).not.toHaveBeenCalled();
    expect(screen.queryByText(zhJson.desktopTakeover.settings.title)).toBeNull();

    cleanup();
    stubDesktopShell(invoke);
    await act(async () => {
      renderHost({ remote: true, withSetting: true });
    });
    expect(invoke).not.toHaveBeenCalled();
    expect(screen.queryByText(zhJson.desktopTakeover.settings.title)).toBeNull();
  });

  it('renders Settings > General offer row and opens the shared ask dialog on click', async () => {
    const locked = loadLockedCopy();
    const status: DesktopTakeoverStatus = {
      eligible: true,
      should_prompt: false,
      in_progress: false,
      managed_by_desktop: false,
    };
    const invoke = vi.fn(async (command: string) => {
      if (command === 'desktop_migration_status') return status;
      throw new Error(`unexpected ${command}`);
    });
    stubDesktopShell(invoke);

    renderHost({ withSetting: true });

    const btn = await screen.findByRole('button', { name: locked.get('desktopTakeover.settings.action.zh')! });
    expect((btn as HTMLButtonElement).disabled).toBe(false);
    expect(screen.queryByRole('dialog')).toBeNull();

    fireEvent.click(btn);
    expect(await screen.findByRole('dialog')).toBeTruthy();
  });

  it('renders Settings > General refused row with disabled button and short reason line', async () => {
    const locked = loadLockedCopy();
    const status: DesktopTakeoverStatus = {
      eligible: true,
      should_prompt: false,
      in_progress: false,
      managed_by_desktop: false,
      refusal_code: 'newer_runtime',
    };
    const invoke = vi.fn(async (command: string) => {
      if (command === 'desktop_migration_status') return status;
      throw new Error(`unexpected ${command}`);
    });
    stubDesktopShell(invoke);

    renderHost({ withSetting: true });

    const btn = (await screen.findByRole('button', {
      name: locked.get('desktopTakeover.settings.action.zh')!,
    })) as HTMLButtonElement;
    expect(btn.disabled).toBe(true);
    expect(screen.getByRole('status').textContent).toBe(locked.get('desktopTakeover.settings.reasons.newerRuntime.zh'));
  });

  it('renders Settings > General managed row with status text and no button', async () => {
    const locked = loadLockedCopy();
    const status: DesktopTakeoverStatus = {
      eligible: false,
      should_prompt: false,
      in_progress: false,
      managed_by_desktop: true,
    };
    const invoke = vi.fn(async (command: string) => {
      if (command === 'desktop_migration_status') return status;
      throw new Error(`unexpected ${command}`);
    });
    stubDesktopShell(invoke);

    renderHost({ withSetting: true });

    const statusBadge = await screen.findByRole('status');
    expect(statusBadge.textContent).toContain(locked.get('desktopTakeover.settings.managed.zh')!);
    expect(screen.getByText(locked.get('desktopTakeover.settings.managedDescription.zh')!)).toBeTruthy();
    expect(screen.queryByRole('button', { name: locked.get('desktopTakeover.settings.action.zh')! })).toBeNull();
  });

  it('hides the Settings row for a Desktop-only install (managed_by_desktop false, eligible false)', async () => {
    const status: DesktopTakeoverStatus = {
      eligible: false,
      should_prompt: false,
      in_progress: false,
      managed_by_desktop: false,
    };
    const invoke = vi.fn(async () => status);
    stubDesktopShell(invoke);

    await act(async () => {
      renderHost({ withSetting: true });
    });

    expect(screen.queryByText(zhJson.desktopTakeover.settings.title)).toBeNull();
  });

  it('disables the Settings row button while a take-over is already in_progress', async () => {
    const locked = loadLockedCopy();
    const status: DesktopTakeoverStatus = {
      eligible: true,
      should_prompt: false,
      in_progress: true,
      managed_by_desktop: false,
    };
    const invoke = vi.fn(async () => status);
    stubDesktopShell(invoke);

    renderHost({ withSetting: true });
    const btn = (await screen.findByRole('button', {
      name: locked.get('desktopTakeover.settings.action.zh')!,
    })) as HTMLButtonElement;
    expect(btn.disabled).toBe(true);
  });

  it('does not re-open a declined ask dialog when the UI language changes', async () => {
    const locked = loadLockedCopy();
    const status: DesktopTakeoverStatus = {
      eligible: true,
      should_prompt: true,
      in_progress: false,
      managed_by_desktop: false,
    };
    const invoke = vi.fn(async (command: string) => {
      if (command === 'desktop_migration_status') return status;
      if (command === 'desktop_migration_dismiss') return null;
      throw new Error(`unexpected ${command}`);
    });
    stubDesktopShell(invoke);

    renderHost();
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: locked.get('desktopTakeover.dialog.decline.zh')! }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    await act(async () => {
      await i18n.changeLanguage('en');
    });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(invoke).toHaveBeenCalledTimes(2);
  });

  it('leaves checking on failed_restore_incomplete using engine unrecovered_kind (all 3 forms) and maps pre-stop failed_restored to generic', async () => {
    const locked = loadLockedCopy();
    const status: DesktopTakeoverStatus = {
      eligible: true,
      should_prompt: true,
      in_progress: false,
      managed_by_desktop: false,
    };
    let nextOutcome: DesktopTakeoverOutcome = {
      code: 'failed_restore_incomplete',
      failed_step: 'install_trampoline',
      unrecovered_kind: 'reinstall_cli',
    };
    const invoke = vi.fn(async (command: string) => {
      if (command === 'desktop_migration_status') return status;
      if (command === 'desktop_migration_start') return nextOutcome;
      throw new Error(`unexpected ${command}`);
    });
    stubDesktopShell(invoke);

    renderHost({ withSetting: true });
    const dialog = await screen.findByRole('dialog');
    // Persistent live region is mounted before checking and aria-busy marks checking.
    expect(within(dialog).getByRole('status').textContent).toBe('');
    fireEvent.click(within(dialog).getByRole('button', { name: locked.get('desktopTakeover.dialog.accept.zh')! }));

    // Reinstall form (4a-iii / 4b) via engine unrecovered_kind (never "Nothing was changed").
    await waitFor(() =>
      expect(dialog.textContent).toContain(locked.get('desktopTakeover.dialog.unrecoveredReinstall.zh')!),
    );
    expect(dialog.textContent).not.toContain('没有改动任何内容');
    fireEvent.click(within(dialog).getAllByRole('button', { name: locked.get('desktopTakeover.dialog.close.zh')! })[0]);
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // Desktop reopen form (3b / 4a-i/ii) via engine unrecovered_kind.
    nextOutcome = {
      code: 'failed_restore_incomplete',
      failed_step: 'start_bundled',
      unrecovered_kind: 'desktop_reopen',
    };
    fireEvent.click(await screen.findByRole('button', { name: locked.get('desktopTakeover.settings.action.zh')! }));
    const reopenDialog = await screen.findByRole('dialog');
    fireEvent.click(within(reopenDialog).getByRole('button', { name: locked.get('desktopTakeover.dialog.accept.zh')! }));
    expect(
      await within(reopenDialog).findByText(locked.get('desktopTakeover.dialog.unrecoveredDesktop.zh')!),
    ).toBeTruthy();
    fireEvent.click(within(reopenDialog).getAllByRole('button', { name: locked.get('desktopTakeover.dialog.close.zh')! })[0]);
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // Pre-stop failed_restored (Precheck) shows generic "Nothing was changed" instead of "running again as before".
    nextOutcome = { code: 'failed_restored', failed_step: 'precheck' };
    fireEvent.click(await screen.findByRole('button', { name: locked.get('desktopTakeover.settings.action.zh')! }));
    const reopened = await screen.findByRole('dialog');
    fireEvent.click(within(reopened).getByRole('button', { name: locked.get('desktopTakeover.dialog.accept.zh')! }));
    expect(await within(reopened).findByText(locked.get('desktopTakeover.dialog.refused.generic.zh')!)).toBeTruthy();
  });

  it('interpolates both versions verbatim for refused_newer_runtime', async () => {
    const locked = loadLockedCopy();
    const status: DesktopTakeoverStatus = {
      eligible: true,
      should_prompt: true,
      in_progress: false,
      managed_by_desktop: false,
    };
    const invoke = vi.fn(async (command: string) => {
      if (command === 'desktop_migration_status') return status;
      if (command === 'desktop_migration_start') {
        return { code: 'refused_newer_runtime', app_version: 'v3.2.15', runtime_version: '3.2.16' };
      }
      throw new Error(`unexpected ${command}`);
    });
    stubDesktopShell(invoke);

    renderHost();
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: locked.get('desktopTakeover.dialog.accept.zh')! }));
    expect(
      await within(dialog).findByText(locked.get('desktopTakeover.dialog.refused.newerRuntime.zh')!),
    ).toBeTruthy();
  });

  it('picks Windows system-tray and no-start-at-login copy on Windows while preserving macOS/Linux/unknown copy', async () => {
    const locked = loadLockedCopy();

    const platforms: Array<{
      name: string;
      nav: { platform?: string; userAgent?: string; userAgentData?: { platform?: string } };
      isWindows: boolean;
    }> = [
      {
        name: 'macos',
        nav: { platform: 'MacIntel', userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)' },
        isWindows: false,
      },
      {
        name: 'linux',
        nav: { platform: 'Linux x86_64', userAgent: 'Mozilla/5.0 (X11; Linux x86_64)' },
        isWindows: false,
      },
      {
        name: 'unknown',
        nav: { platform: '', userAgent: '' },
        isWindows: false,
      },
      {
        name: 'windows-ua-without-userAgentData',
        nav: {
          platform: '',
          userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Edg/131.0.0.0',
          userAgentData: undefined,
        },
        isWindows: true,
      },
      {
        name: 'windows-webview2',
        nav: {
          platform: 'Win32',
          userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Edg/131.0.0.0',
          userAgentData: { platform: 'Windows' },
        },
        isWindows: true,
      },
    ];

    for (const p of platforms) {
      for (const locale of ['zh', 'en'] as const) {
        await i18n.changeLanguage(locale);
        stubNavigatorPlatform(p.nav);

        // 1. Reloaded failed_restored dialog
        const reloadedStatus: DesktopTakeoverStatus = {
          eligible: true,
          should_prompt: false,
          in_progress: false,
          managed_by_desktop: false,
          last_outcome_id: 11,
          last_outcome: { code: 'failed_restored', failed_step: 'start_bundled' },
        };
        const reloadInvoke = vi.fn(async (command: string) => {
          if (command === 'desktop_migration_status') return reloadedStatus;
          if (command === 'desktop_migration_ack_outcome') return null;
          throw new Error(`unexpected ${command}`);
        });
        stubDesktopShell(reloadInvoke);
        renderHost();

        const reloadDialog = await screen.findByRole('dialog');
        const expectedFailedRestored = p.isWindows
          ? locked.get(`desktopTakeover.dialog.failedRestoredWindows.${locale}`)!
          : (locale === 'zh'
            ? locked.get('desktopTakeover.dialog.failedRestored.zh')!
            : enJson.desktopTakeover.dialog.failedRestored);
        expect(reloadDialog.textContent, `${p.name}/${locale} reload failed_restored`).toContain(expectedFailedRestored);
        if (p.isWindows) {
          expect(reloadDialog.textContent).not.toContain('start-at-login');
          expect(reloadDialog.textContent).not.toContain('登录自启');
        }
        cleanup();

        // 2. Settings > General pending_recovery reason
        const settingsPendingStatus: DesktopTakeoverStatus = {
          eligible: true,
          should_prompt: false,
          in_progress: false,
          managed_by_desktop: false,
          refusal_code: 'pending_recovery',
        };
        stubDesktopShell(vi.fn(async () => settingsPendingStatus));
        renderHost({ withSetting: true });
        const reasonStatus = await screen.findByRole('status');
        const expectedSettingsPending = p.isWindows
          ? locked.get(`desktopTakeover.settings.reasons.pendingRecoveryWindows.${locale}`)!
          : (locale === 'zh'
            ? locked.get('desktopTakeover.settings.reasons.pendingRecovery.zh')!
            : enJson.desktopTakeover.settings.reasons.pendingRecovery);
        expect(reasonStatus.textContent, `${p.name}/${locale} settings pending_recovery`).toBe(expectedSettingsPending);
        cleanup();

        // 3. Interactive outcomes: failed_restored, refused_pending_recovery, and all 3 unrecovered forms
        const askStatus: DesktopTakeoverStatus = {
          eligible: true,
          should_prompt: true,
          in_progress: false,
          managed_by_desktop: false,
        };
        const interactiveCases: Array<{
          label: string;
          outcome: DesktopTakeoverOutcome;
          expected: string;
        }> = [
          {
            label: 'failed_restored',
            outcome: { code: 'failed_restored', failed_step: 'start_bundled' },
            expected: expectedFailedRestored,
          },
          {
            label: 'refused_pending_recovery',
            outcome: { code: 'refused_pending_recovery' },
            expected: p.isWindows
              ? locked.get(`desktopTakeover.dialog.refused.pendingRecoveryWindows.${locale}`)!
              : (locale === 'zh'
                ? locked.get('desktopTakeover.dialog.refused.pendingRecovery.zh')!
                : enJson.desktopTakeover.dialog.refused.pendingRecovery),
          },
          {
            label: 'unrecovered_cli',
            outcome: { code: 'failed_restore_incomplete', failed_step: 'stop_cli', unrecovered_kind: 'cli_launcher_intact' },
            expected: p.isWindows
              ? locked.get(`desktopTakeover.dialog.unrecoveredCliWindows.${locale}`)!
              : locked.get(`desktopTakeover.dialog.unrecoveredCli.${locale}`)!,
          },
          {
            label: 'unrecovered_desktop',
            outcome: { code: 'failed_restore_incomplete', failed_step: 'start_bundled', unrecovered_kind: 'desktop_reopen' },
            expected: p.isWindows
              ? locked.get(`desktopTakeover.dialog.unrecoveredDesktopWindows.${locale}`)!
              : (locale === 'zh'
                ? locked.get('desktopTakeover.dialog.unrecoveredDesktop.zh')!
                : enJson.desktopTakeover.dialog.unrecoveredDesktop),
          },
          {
            label: 'unrecovered_reinstall',
            outcome: { code: 'failed_restore_incomplete', failed_step: 'install_trampoline', unrecovered_kind: 'reinstall_cli' },
            expected: p.isWindows
              ? locked.get(`desktopTakeover.dialog.unrecoveredReinstallWindows.${locale}`)!
              : locked.get(`desktopTakeover.dialog.unrecoveredReinstall.${locale}`)!,
          },
        ];

        const acceptLabel = locale === 'zh' ? zhJson.desktopTakeover.dialog.accept : enJson.desktopTakeover.dialog.accept;
        for (const item of interactiveCases) {
          stubDesktopShell(vi.fn(async (command: string) => {
            if (command === 'desktop_migration_status') return askStatus;
            if (command === 'desktop_migration_start') return item.outcome;
            throw new Error(`unexpected ${command}`);
          }));
          renderHost();
          const dialog = await screen.findByRole('dialog');
          fireEvent.click(within(dialog).getByRole('button', { name: acceptLabel }));
          await waitFor(() =>
            expect(dialog.textContent, `${p.name}/${locale}/${item.label}`).toContain(item.expected),
          );
          if (p.isWindows && item.label !== 'failed_restored') {
            expect(dialog.textContent).toContain(locale === 'zh' ? '系统托盘' : 'system tray');
          }
          if (p.isWindows && item.label === 'unrecovered_reinstall') {
            expect(dialog.textContent).toContain('PowerShell');
            expect(dialog.textContent).not.toContain(locale === 'zh' ? '终端' : 'terminal');
          }
          cleanup();
        }
      }
    }
  });
});
