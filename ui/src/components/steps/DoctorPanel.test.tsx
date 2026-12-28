/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({
  doctor: vi.fn(),
}));
const showToast = vi.hoisted(() => vi.fn());
const copyTextToClipboard = vi.hoisted(() => vi.fn());
vi.mock('../../lib/utils', async (importOriginal) => ({
  ...await importOriginal<typeof import('../../lib/utils')>(),
  copyTextToClipboard,
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock('../../context/ApiContext', () => ({
  useApi: () => api,
}));
vi.mock('../../context/ToastContext', () => ({
  useToast: () => ({ showToast }),
}));

import { DoctorPanel } from './DoctorPanel';

const healthyReport = {
  ok: true,
  summary: { pass: 2, warn: 0, fail: 0 },
  groups: [
    {
      name: 'Environment',
      items: [{ status: 'pass', message: 'Python OK' }],
    },
  ],
};

beforeEach(() => {
  api.doctor.mockReset();
  showToast.mockReset();
});

afterEach(cleanup);

it('copies just the terminal command from Diagnostics', async () => {
  const action = 'export PATH="$PATH:$HOME/.local/bin"';
  copyTextToClipboard.mockResolvedValueOnce(true);
  api.doctor.mockResolvedValueOnce({
    ...healthyReport,
    groups: [{ name: 'Local CLI', items: [{ status: 'warn', message: 'Terminal PATH', action, copy_action: true }] }],
  });
  render(<MemoryRouter><DoctorPanel isPage /></MemoryRouter>);
  expect(await screen.findByText(action)).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'common.copy' }));
  expect(copyTextToClipboard).toHaveBeenCalledWith(action);
  await waitFor(() => expect(showToast).toHaveBeenCalledWith('common.copied', 'success'));
});

describe('DoctorPanel load errors and refusal handling', () => {
  it('shows loadErrorInitial instead of metricHealthIssues on initial failure, keeps report on 500 re-run, and drops it on 403 refusal', async () => {
    api.doctor
      .mockRejectedValueOnce(Object.assign(new Error('offline'), { status: 500 }))
      .mockResolvedValueOnce(healthyReport)
      .mockRejectedValueOnce(Object.assign(new Error('transient'), { status: 503 }))
      .mockRejectedValueOnce(Object.assign(new Error('forbidden'), { status: 403 }));

    render(
      <MemoryRouter>
        <DoctorPanel />
      </MemoryRouter>,
    );

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('waits.loadErrorInitial');
    expect(screen.queryByText('dashboard.metricHealthIssues')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    expect(await screen.findByText('Python OK')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'doctor.runChecks' }));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('waits.loadError'));
    expect(screen.getByText('Python OK')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'doctor.runChecks' }));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('waits.loadErrorInitial'));
    expect(screen.queryByText('Python OK')).toBeNull();
  });
});
