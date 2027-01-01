/** @vitest-environment jsdom */
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import { EngineDoesNotStartSteps } from './EngineDoesNotStartSteps';

const mocks = vi.hoisted(() => ({ startRuntime: vi.fn(), manages: true }));
vi.mock('../settings/models/modelsApi', () => ({ modelsApi: { startRuntime: mocks.startRuntime } }));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({ capabilities: { can_manage_instance: mocks.manages } }),
}));
afterEach(() => { cleanup(); vi.clearAllMocks(); mocks.manages = true; });

it.each(['comes up', 'fails again'])('tries the engine at once, and can be pressed again when it %s', async (ends) => {
  let settle: () => void = () => {};
  mocks.startRuntime.mockReturnValue(new Promise((resolve, reject) => {
    settle = () => (ends === 'comes up' ? resolve({}) : reject(new Error('engine_down')));
  }));
  render(<MemoryRouter><EngineDoesNotStartSteps /></MemoryRouter>);
  const retry = screen.getByRole('button', { name: 'common.retry' }) as HTMLButtonElement;
  fireEvent.click(retry);
  fireEvent.click(retry);
  expect(mocks.startRuntime).toHaveBeenCalledOnce();
  expect(retry.disabled).toBe(true);
  await act(async () => settle());
  expect(retry.disabled).toBe(false);
  expect(screen.getByRole('button', { name: 'chat.failureNextStep.openModels' })).toBeTruthy();
});

it('tells a guest who can help, and gives him no button', () => {
  mocks.manages = false;
  render(<MemoryRouter><EngineDoesNotStartSteps /></MemoryRouter>);
  expect(screen.queryByRole('button')).toBeNull();
  expect(screen.getByText('chat.failureNextStep.askAdmin')).toBeTruthy();
});
