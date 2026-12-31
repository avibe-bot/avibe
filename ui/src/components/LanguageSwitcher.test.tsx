/* @vitest-environment jsdom */

import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ToastProvider } from '../context/ToastProvider';
import { LanguageSwitcher } from './LanguageSwitcher';

const api = vi.hoisted(() => ({ getConfig: vi.fn(), mutateConfig: vi.fn() }));
const authorization = vi.hoisted(() => ({
  capabilities: { can_manage_instance: true },
  ownsInstance: true as boolean | undefined,
}));
const i18n = vi.hoisted(() => ({
  language: 'en',
  // The Web UI's instance holds only the language it loaded (src/i18n/app.ts).
  options: { resources: { en: {} } },
  loadLanguages: vi.fn(async () => undefined),
  changeLanguage: vi.fn(),
}));

vi.mock('../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => authorization,
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n }),
}));

// The real provider, not a stub: a failed instance save is reported through it,
// and every surface that mounts this switcher sits inside one (App nests
// ToastProvider above the router, which covers the wizard chrome too).
const renderSwitcher = () => render(
  <ToastProvider>
    <LanguageSwitcher />
  </ToastProvider>,
);

beforeEach(() => {
  authorization.capabilities.can_manage_instance = true;
  authorization.ownsInstance = true;
  i18n.language = 'en';
  i18n.changeLanguage.mockResolvedValue(undefined);
  api.getConfig.mockResolvedValue({ language: 'en' });
  api.mutateConfig.mockResolvedValue(undefined);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('LanguageSwitcher keeps only what the reader picks', () => {
  beforeEach(() => window.localStorage.clear());

  it('keeps a pick of another language', async () => {
    const user = userEvent.setup();
    renderSwitcher();

    await user.click(screen.getByRole('button', { name: 'language.en' }));
    await user.click(screen.getByRole('option', { name: 'language.zh' }));

    expect(window.localStorage.getItem('i18nextLng')).toBe('zh');
  });

  it('keeps a pick of the language already on screen, without changing or saving anything else', async () => {
    const user = userEvent.setup();
    renderSwitcher();

    await user.click(screen.getByRole('button', { name: 'language.en' }));
    await user.click(screen.getByRole('option', { name: 'language.en' }));

    expect(window.localStorage.getItem('i18nextLng')).toBe('en');
    expect(i18n.changeLanguage).not.toHaveBeenCalled();
    expect(api.mutateConfig).not.toHaveBeenCalled();
  });
});

describe('LanguageSwitcher menu', () => {
  it('stands outside the box it was opened from, above a phone sheet, and Escape closes it', async () => {
    const user = userEvent.setup();
    const { container } = renderSwitcher();
    const trigger = screen.getByRole('button', { name: 'language.en' });
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
    await user.click(trigger);
    const menu = screen.getByRole('listbox');
    // A sheet that scrolls would cut a menu drawn inside it.
    expect(container.contains(menu)).toBe(false);
    expect(menu.className).toContain('z-[70]');
    expect(screen.getByRole('option', { name: 'language.en' }).getAttribute('aria-selected')).toBe('true');
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('listbox')).toBeNull();
  });
});

describe('LanguageSwitcher over a sheet', () => {
  it('closes on a press beside it and takes that press for itself', async () => {
    const closeSheet = vi.fn();
    const user = userEvent.setup();
    render(
      <ToastProvider>
        <button type="button" data-testid="backdrop" onClick={closeSheet} />
        <LanguageSwitcher />
      </ToastProvider>,
    );
    await user.click(screen.getByRole('button', { name: 'language.en' }));
    // The sheet's backdrop takes no pointer while the menu is open, so the press lands on the page.
    await expect(user.click(screen.getByTestId('backdrop'))).rejects.toThrow(/pointer-events/);
    await userEvent.setup({ pointerEventsCheck: 0 }).click(document.documentElement);
    await waitFor(() => expect(screen.queryByRole('listbox')).toBeNull());
    expect(closeSheet).not.toHaveBeenCalled();
    await user.click(screen.getByTestId('backdrop'));
    expect(closeSheet).toHaveBeenCalledTimes(1);
  });
});

describe('LanguageSwitcher role-aware persistence', () => {
  it('keeps a member browser preference without reading or writing the instance default', async () => {
    authorization.capabilities.can_manage_instance = false;
    const user = userEvent.setup();
    renderSwitcher();

    await user.click(screen.getByRole('button', { name: 'language.en' }));
    await user.click(screen.getByRole('option', { name: 'language.zh' }));

    expect(i18n.changeLanguage).toHaveBeenCalledWith('zh');
    expect(api.getConfig).not.toHaveBeenCalled();
    expect(api.mutateConfig).not.toHaveBeenCalled();
  });

  // Saved, it would be the owner's language on the next load.
  // Nor while it is not known yet: a session kept by an earlier version does not say.
  it.each([false, undefined])('keeps the pick of somebody who manages an Avibe that is not theirs in their browser (own: %s)', async (own) => {
    authorization.ownsInstance = own;
    const user = userEvent.setup();
    renderSwitcher();

    await user.click(screen.getByRole('button', { name: 'language.en' }));
    await user.click(screen.getByRole('option', { name: 'language.zh' }));

    expect(i18n.changeLanguage).toHaveBeenCalledWith('zh');
    expect(api.mutateConfig).not.toHaveBeenCalled();
    expect(window.localStorage.getItem('i18nextLng')).toBe('zh');
  });

  it('persists an owner language change to the instance config', async () => {
    const user = userEvent.setup();
    renderSwitcher();

    await user.click(screen.getByRole('button', { name: 'language.en' }));
    await user.click(screen.getByRole('option', { name: 'language.zh' }));

    expect(i18n.changeLanguage).toHaveBeenCalledWith('zh');
    expect(api.mutateConfig).toHaveBeenCalledOnce();
  });
});

// The Web UI downloads one language's copy at a time and switches once it has
// arrived (src/i18n/app.ts); until then the language on screen is the old one.
describe('LanguageSwitcher with languages downloaded on demand', () => {
  it('readies every language it offers when it appears', () => {
    renderSwitcher();

    expect(i18n.loadLanguages).toHaveBeenCalledWith(['en', 'zh']);
  });

  it('lets the reader go back while the language they picked is still on its way', async () => {
    let arrive!: () => void;
    i18n.changeLanguage.mockImplementationOnce(() => new Promise<void>((resolve) => { arrive = resolve; }));
    const user = userEvent.setup();
    renderSwitcher();

    await user.click(screen.getByRole('button', { name: 'language.en' }));
    await user.click(screen.getByRole('option', { name: 'language.zh' }));
    await user.click(screen.getByRole('button', { name: 'language.en' }));
    await user.click(screen.getByRole('option', { name: 'language.en' }));

    expect(i18n.changeLanguage).toHaveBeenLastCalledWith('en');
    await waitFor(() => expect(api.mutateConfig).toHaveBeenCalledTimes(2));
    expect(api.mutateConfig).toHaveBeenLastCalledWith([{ kind: 'set', path: ['language'], value: 'en' }]);
    arrive();
  });
});
