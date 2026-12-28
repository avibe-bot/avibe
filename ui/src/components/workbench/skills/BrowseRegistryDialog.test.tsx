/* @vitest-environment jsdom */

import { createInstance } from 'i18next';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ToastProvider } from '../../../context/ToastProvider';
import en from '../../../i18n/en.json';
import { BrowseRegistryDialog } from './BrowseRegistryDialog';

const api = {
  findSkills: vi.fn(),
  addSkill: vi.fn(),
};

vi.mock('../../../context/ApiContext', async (original) => ({
  ...(await original<typeof import('../../../context/ApiContext')>()),
  useApi: () => api,
}));

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

const item = {
  id: 'sk_1',
  name: 'git-flow',
  owner: 'avibe',
  repo: 'skills',
  description: 'Git helpers',
  installSource: 'avibe/skills/git-flow',
  tags: ['git'],
  stars: 42,
  aiScore: 92,
};

beforeEach(() => {
  vi.useFakeTimers();
  api.findSkills.mockReset();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('BrowseRegistryDialog load errors and refusal handling', () => {
  it('hides counts and empty state on initial failure, preserves typed query on retry, and drops results on 403 refusal', async () => {
    api.findSkills
      .mockRejectedValueOnce(Object.assign(new Error('registry down'), { status: 500 }))
      .mockResolvedValueOnce({ ok: true, skills: [item] })
      .mockRejectedValueOnce(Object.assign(new Error('forbidden'), { status: 403 }));

    render(
      <I18nextProvider i18n={i18n}>
        <ToastProvider>
          <BrowseRegistryDialog
            scope="global"
            installedNames={new Set()}
            onClose={vi.fn()}
            onInstalled={vi.fn()}
          />
        </ToastProvider>
      </I18nextProvider>,
    );

    // Before first answer: loading indicator shown, no empty state or 0 count.
    expect(screen.getByText(en.common.loading)).toBeTruthy();
    expect(screen.queryByText(en.skills.browse.empty)).toBeNull();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(250);
    });

    expect(screen.getByRole('alert').textContent).toContain(en.waits.loadErrorInitial);
    expect(screen.queryByText(en.skills.browse.empty)).toBeNull();

    const searchInput = screen.getByPlaceholderText(en.skills.browse.searchPlaceholder) as HTMLInputElement;
    fireEvent.change(searchInput, { target: { value: 'git' } });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(250);
    });
    expect(screen.getByText('git-flow')).toBeTruthy();
    expect(searchInput.value).toBe('git');

    // Type a new query that is refused with 403: prior results vanish, query stays intact, Retry offered.
    fireEvent.change(searchInput, { target: { value: 'secret' } });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(250);
    });
    expect(screen.queryByText('git-flow')).toBeNull();
    expect(screen.getByRole('alert').textContent).toContain(en.waits.loadErrorInitial);
    expect(searchInput.value).toBe('secret');
    expect(screen.getByRole('button', { name: en.common.retry })).toBeTruthy();
  });
});
