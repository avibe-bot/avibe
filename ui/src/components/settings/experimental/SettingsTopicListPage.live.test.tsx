/* @vitest-environment jsdom */

// End-to-end switch-to-shell integration: tapping the Topics switch waits for
// the server's PUT answer before announcing `EXPERIMENTS_CHANGED_EVENT`, then
// `AuthGuard` re-reads `/api/session` and flips `useTopicListEnabled()` in
// place without remounting the shell or losing text standing in an input.
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useEffect, useState } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { AuthGuard } from '@/App';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import { useTopicListEnabled } from '@/lib/topicList/useTopicListEnabled';
import { SettingsTopicListPage } from './SettingsTopicListPage';
import { TOPIC_LIST_SETTING_PATH } from './topicListSettingApi';

vi.hoisted(() => {
  vi.stubGlobal('matchMedia', vi.fn().mockImplementation((query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  })));
});

const { api, apiFetch, status } = vi.hoisted(() => ({
  api: {
    getAuthSession: vi.fn(),
    getConfig: vi.fn(),
    mutateConfig: vi.fn(),
  },
  apiFetch: vi.fn(),
  status: { control: vi.fn() },
}));

vi.mock('@/context/ApiContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/context/ApiContext')>()),
  useApi: () => api,
}));
vi.mock('@/context/StatusContext', () => ({ useStatus: () => status }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const answer = (body: unknown, code = 200) => new Response(JSON.stringify(body), { status: code });

const ownerSession = (topicList: boolean) => ({
  remote: false as const,
  authenticated: true as const,
  instance_kind: 'personal' as const,
  instance_role: 'owner' as const,
  capabilities: OWNER_INSTANCE_CAPABILITIES,
  author_id: 'local',
  topic_list: topicList,
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  window.localStorage.clear();
});

describe('SettingsTopicListPage live changeover through AuthGuard', () => {
  it('changes the open page over only after PUT answers, keeping mounts and typed input intact', async () => {
    let serverEnabled = false;
    let resolvePut!: (response: Response) => void;

    api.getConfig.mockResolvedValue({ mode: 'self_host', setup_state: { needs_setup: false } });
    api.getAuthSession.mockImplementation(async () => ownerSession(serverEnabled));
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === TOPIC_LIST_SETTING_PATH && !init?.method) {
        return answer({ enabled: serverEnabled });
      }
      if (path === TOPIC_LIST_SETTING_PATH && init?.method === 'PUT') {
        const body = JSON.parse(String(init.body)) as { enabled: boolean };
        return new Promise<Response>((resolve) => {
          resolvePut = (res) => {
            serverEnabled = body.enabled;
            resolve(res);
          };
        });
      }
      return answer({ ok: false }, 404);
    });

    let mounts = 0;
    const MountedWorkbench = () => {
      const enabled = useTopicListEnabled();
      const [draft, setDraft] = useState('');
      useEffect(() => { mounts += 1; }, []);
      return (
        <div>
          <div data-testid="live-mode">{enabled ? 'topics' : 'projects'}</div>
          <input
            aria-label="Composer draft"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
          />
          <SettingsTopicListPage />
        </div>
      );
    };

    render(
      <MemoryRouter initialEntries={['/settings/experimental/topics']}>
        <AuthGuard>
          <MountedWorkbench />
        </AuthGuard>
      </MemoryRouter>,
    );

    expect((await screen.findByTestId('live-mode')).textContent).toBe('projects');
    const toggle = screen.getByRole('switch', { name: 'settings.experimental.topicList.title' }) as HTMLButtonElement;
    await waitFor(() => expect(toggle.disabled).toBe(false));
    expect(mounts).toBe(1);

    const input = screen.getByLabelText('Composer draft') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'still typing this message' } });
    expect(input.value).toBe('still typing this message');

    const sessionReadsBeforeTap = api.getAuthSession.mock.calls.length;
    fireEvent.click(toggle);
    // At the tap: switch reflects desired state, but AuthGuard has NOT re-read or flipped yet.
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    expect(screen.getByTestId('live-mode').textContent).toBe('projects');
    expect(api.getAuthSession.mock.calls.length).toBe(sessionReadsBeforeTap);

    // Server finishes moving chats and answers PUT { enabled: true }.
    await act(async () => {
      resolvePut(answer({ enabled: true }));
    });
    await waitFor(() => expect(screen.getByTestId('live-mode').textContent).toBe('topics'));
    expect(mounts).toBe(1);
    expect((screen.getByLabelText('Composer draft') as HTMLInputElement).value).toBe('still typing this message');

    // Turn back off: same guarantee.
    fireEvent.click(toggle);
    expect(screen.getByTestId('live-mode').textContent).toBe('topics');
    await act(async () => {
      resolvePut(answer({ enabled: false }));
    });
    await waitFor(() => expect(screen.getByTestId('live-mode').textContent).toBe('projects'));
    expect(mounts).toBe(1);
    expect((screen.getByLabelText('Composer draft') as HTMLInputElement).value).toBe('still typing this message');
  });
});
