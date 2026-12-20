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
      ['desktopTakeover.dialog.unrecoveredCli.zh', dt.dialog.unrecoveredCli],
      ['desktopTakeover.dialog.unrecoveredCli.en', enJson.desktopTakeover.dialog.unrecoveredCli],
      ['desktopTakeover.dialog.unrecoveredDesktop.zh', dt.dialog.unrecoveredDesktop],
      ['desktopTakeover.dialog.unrecoveredReinstall.zh', dt.dialog.unrecoveredReinstall],
      ['desktopTakeover.dialog.unrecoveredReinstall.en', enJson.desktopTakeover.dialog.unrecoveredReinstall],
      ['desktopTakeover.dialog.refused.databaseAhead.zh', dt.dialog.refused.databaseAhead],
      ['desktopTakeover.dialog.refused.newerRuntimeNoVersions.zh', dt.dialog.refused.newerRuntimeNoVersions],
      ['desktopTakeover.dialog.refused.versionCheckUnavailable.zh', dt.dialog.refused.versionCheckUnavailable],
      ['desktopTakeover.dialog.refused.databaseCheckUnavailable.zh', dt.dialog.refused.databaseCheckUnavailable],
      ['desktopTakeover.dialog.refused.unverifiedLauncher.zh', dt.dialog.refused.unverifiedLauncher],
      ['desktopTakeover.dialog.refused.bundledUnavailable.zh', dt.dialog.refused.bundledUnavailable],
      ['desktopTakeover.dialog.refused.targetChanged.zh', dt.dialog.refused.targetChanged],
      ['desktopTakeover.dialog.refused.pendingRecovery.zh', dt.dialog.refused.pendingRecovery],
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
});
