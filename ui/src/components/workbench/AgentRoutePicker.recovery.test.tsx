/* @vitest-environment jsdom */

import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { VibeAgentBrief } from '../../context/ApiContext';

const menuState = vi.hoisted(() => ({
  mounts: 0,
  shouldThrow: false,
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

vi.mock('../../lib/modelLabelMemory', () => ({
  useRememberedModelLabel: () => null,
  useRememberedFastModel: () => null,
  useRememberedEffortMenus: () => undefined,
}));

vi.mock('./AgentRoutePickerMenu', () => ({
  AgentRoutePickerMenu: ({ initialOpen }: { initialOpen?: boolean }) => {
    menuState.mounts += 1;
    if (menuState.shouldThrow) {
      throw new TypeError('Failed to fetch dynamically imported module: AgentRoutePickerMenu.js');
    }
    return <div data-testid="route-picker-menu" data-open={String(Boolean(initialOpen))} />;
  },
}));

import { AgentRoutePicker } from './AgentRoutePicker';

const AGENT: VibeAgentBrief = {
  id: 'agt-claude',
  name: 'claude',
  display_name: 'Claude',
  backend: 'claude',
  model: 'claude-sonnet-4',
  reasoning_effort: null,
  enabled: true,
} as VibeAgentBrief;

beforeEach(() => {
  menuState.mounts = 0;
  menuState.shouldThrow = false;
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('AgentRoutePicker lazy menu isolation and recovery', () => {
  it('stays closed without mounting the menu chunk, isolates a transient load error, and recovers on retry', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    const user = userEvent.setup();

    try {
      render(
        <MemoryRouter>
          <AgentRoutePicker
            presentation="compact"
            value={{ agent_name: 'claude', agent_backend: 'claude', model: 'claude-sonnet-4' }}
            agents={[AGENT]}
            onChange={vi.fn()}
          />
        </MemoryRouter>,
      );

      // Closed initial paint renders only the lightweight trigger without mounting the menu.
      const trigger = screen.getByRole('button', { name: /Claude/i });
      expect(trigger.getAttribute('aria-expanded')).toBe('false');
      expect(menuState.mounts).toBe(0);

      // A transient chunk error during first open degrades back to the closed trigger.
      menuState.shouldThrow = true;
      await user.click(trigger);
      expect(screen.queryByTestId('route-picker-menu')).toBeNull();
      expect(screen.getByRole('button', { name: /Claude/i })).toBeTruthy();

      // Next click retries cleanly and opens the menu.
      menuState.shouldThrow = false;
      await user.click(screen.getByRole('button', { name: /Claude/i }));
      const menu = await screen.findByTestId('route-picker-menu');
      expect(menu.getAttribute('data-open')).toBe('true');
    } finally {
      menuState.shouldThrow = false;
      consoleError.mockRestore();
    }
  });
});
