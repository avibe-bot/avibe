// @vitest-environment jsdom
//
// Migration is optional on the way to the gateway: declining the takeover the
// card offers still makes the switch, while declining an import asked for from
// the Direct strip leaves the backend on Direct.
import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';
import type { AgentSupply, MigrationItem, RuntimeDependency } from './types';

const showToast = vi.hoisted(() => vi.fn());
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast }) }));

import { BackendSupplyModeCard } from './BackendSupplyModeCard';
import { modelsApi } from './modelsApi';

const DIRECT: AgentSupply = { backend: 'claude', cli_present: true, mode: 'direct', menu_kind: 'fixed' };

const CLAUDE_KEY: MigrationItem = {
  id: 'mig_claude_key',
  backend: 'claude',
  kind: 'api_key',
  masked_detail: 'sk-ant-…1c05',
  proposed_action: 'import',
  selected: true,
  notes_key: null,
  vendor: 'anthropic',
  display_name: 'Anthropic',
  masked_credential: 'sk-ant-…1c05',
};

const RUNTIME: RuntimeDependency = {
  contract_version: 23,
  manifest: { name: 'cliproxyapi', resolution: 'resolved', version: '1', source_sha: 'a'.repeat(40), assets: [] },
  status: { installed_version: '1', verified: true, health: 'ok' },
};

beforeEach(async () => {
  await i18n.changeLanguage('en');
  vi.spyOn(modelsApi, 'listAgents').mockResolvedValue([DIRECT]);
  vi.spyOn(modelsApi, 'getRuntimeStatus').mockResolvedValue(RUNTIME);
  vi.spyOn(modelsApi, 'scanMigration').mockResolvedValue({ items: [CLAUDE_KEY] });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  showToast.mockReset();
});

const renderCard = () =>
  render(
    <MemoryRouter>
      <I18nextProvider i18n={i18n}>
        <BackendSupplyModeCard backend="claude" />
      </I18nextProvider>
    </MemoryRouter>,
  );

describe('BackendSupplyModeCard', () => {
  it('offers the Avibe gateway model link without native configuration scanning or direct mode', async () => {
    vi.mocked(modelsApi.listAgents).mockResolvedValue([{ backend: 'vibey', cli_present: false, mode: 'hub', menu_kind: 'fixed' }]);
    const setMode = vi.spyOn(modelsApi, 'setAgentMode');
    render(
      <MemoryRouter>
        <I18nextProvider i18n={i18n}><BackendSupplyModeCard backend="vibey" /></I18nextProvider>
      </MemoryRouter>,
    );
    const hub = await screen.findByRole('radio', { name: /Managed by Model Hub/ });
    expect(hub.getAttribute('aria-checked')).toBe('true');
    expect(screen.getByRole('link', { name: 'Open Models page' }).getAttribute('href')).toBe('/settings/models');
    expect(screen.queryByRole('radio', { name: /Own login/ })).toBeNull();
    await userEvent.click(hub);
    expect(modelsApi.scanMigration).not.toHaveBeenCalled();
    expect(setMode).not.toHaveBeenCalled();
  });

  it.each([
    ['en', 'On Model Hub · no provider enabled yet, the next turn will fail. Add or enable a provider on the Models page to bring it back.'],
    ['zh', '已接入模型网关 · 还没有启用任何供应商，下一个回合会失败。去「模型」页添加或启用供应商即可恢复。'],
  ])('punctuates the warning and its fix as one %s sentence pair', async (language, banner) => {
    await i18n.changeLanguage(language);
    vi.mocked(modelsApi.listAgents).mockResolvedValue([
      { backend: 'vibey', cli_present: false, mode: 'hub', menu_kind: 'fixed', sources: { order: [] } },
    ]);
    render(
      <MemoryRouter>
        <I18nextProvider i18n={i18n}><BackendSupplyModeCard backend="vibey" /></I18nextProvider>
      </MemoryRouter>,
    );
    expect((await screen.findByText(banner)).textContent).toBe(banner);
  });

  it.each([
    ['en', "On Model Hub · the providers in default routing aren't usable in this version"],
    ['zh', '已接入模型网关 · 默认路由里的供应商在当前版本用不了'],
  ])('shows the set-aside warning without claiming no provider is enabled in %s', async (language, banner) => {
    await i18n.changeLanguage(language);
    vi.mocked(modelsApi.listAgents).mockResolvedValue([
      { backend: 'vibey', cli_present: false, mode: 'hub', menu_kind: 'fixed', sources: { order: [], set_aside_order: ['src_future01'] } },
    ]);
    render(
      <MemoryRouter>
        <I18nextProvider i18n={i18n}><BackendSupplyModeCard backend="vibey" /></I18nextProvider>
      </MemoryRouter>,
    );
    expect((await screen.findByText(banner)).textContent).toBe(banner);
    expect(screen.queryByText(/no provider enabled|还没有启用任何供应商/)).toBeNull();
  });

  it.each([
    ['switching to the gateway', /Managed by Model Hub/, true],
    ['importing from the Direct strip', null, false],
  ] as const)('declining the migration offered while %s', async (_, radio, switches) => {
    const apply = vi.spyOn(modelsApi, 'applyMigration');
    const setMode = vi.spyOn(modelsApi, 'setAgentMode').mockResolvedValue({ ...DIRECT, mode: 'hub' });
    renderCard();

    if (radio) await userEvent.click(await screen.findByRole('radio', { name: radio }));
    else await userEvent.click(await screen.findByRole('button', { name: /Import to Model Hub/ }));
    const dialog = await screen.findByRole('dialog');
    await waitFor(() => expect(within(dialog).getByText('Anthropic')).toBeTruthy());
    expect(setMode).not.toHaveBeenCalled();
    await userEvent.click(within(dialog).getByRole('button', { name: 'Later' }));

    if (switches) {
      await waitFor(() => expect(setMode).toHaveBeenCalledWith('claude', 'hub'));
      await waitFor(() => expect(showToast).toHaveBeenCalledWith('Now managed by Model Hub', 'success'));
    } else {
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(setMode).not.toHaveBeenCalled();
    }
    expect(apply).not.toHaveBeenCalled();
  });

  it('names a silent project before import and keeps MigrationDialog open with the post-import notice after apply, without declining the switch on close', async () => {
    vi.mocked(modelsApi.scanMigration).mockResolvedValue({
      items: [CLAUDE_KEY],
      silent_projects: ['Archive'],
    });
    vi.spyOn(modelsApi, 'applyMigration').mockResolvedValue({
      applied: 1,
      sources: [],
      silent_projects: ['Archive'],
    });
    const setMode = vi.spyOn(modelsApi, 'setAgentMode');
    renderCard();

    await userEvent.click(await screen.findByRole('radio', { name: /Managed by Model Hub/ }));
    const dialog = await screen.findByRole('dialog');
    await waitFor(() => expect(within(dialog).getByText('Anthropic')).toBeTruthy());
    // Before import, the switch-card dialog scoped to claude names the silent project.
    expect(within(dialog).getByText('Archive')).toBeTruthy();
    expect(within(dialog).getByText("Avibe can't read this project's folder right now.")).toBeTruthy();

    await userEvent.click(within(dialog).getByRole('button', { name: 'Start migration' }));

    // After import, the pre-import box is replaced by the post-import sentence (never both);
    // closing it never triggers the decline switch path.
    expect(await within(dialog).findByText(
      '"Archive" didn\'t respond, so the keys in it weren\'t imported this time. They will be listed again once it is back.',
    )).toBeTruthy();
    expect(within(dialog).queryByText("Avibe can't read this project's folder right now.")).toBeNull();
    await userEvent.click(within(dialog).getAllByRole('button', { name: 'Close' }).at(-1)!);
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(setMode).not.toHaveBeenCalled();
  });
});
