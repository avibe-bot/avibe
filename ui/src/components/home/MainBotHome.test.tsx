/* @vitest-environment jsdom */

import { type ComponentType, useImperativeHandle } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { preloadableLazy, type PreloadableLazy } from '../../lib/preloadableLazy';
import type { ComposerProps } from '../workbench/Composer';

type GuideProps = {
  owner: boolean;
  noModel: boolean;
  name: string;
  onAsk: (ask: string) => void;
};

const mocks = vi.hoisted(() => ({
  loadHomeGuide: vi.fn<() => Promise<ComponentType<GuideProps>>>(),
  reportNativePageReloadReason: vi.fn(),
  apiFetch: vi.fn(),
  setDraft: vi.fn(),
  composerProps: null as ComposerProps | null,
  api: {
    getVersion: vi.fn(),
  },
  activeLazyHomeGuide: null as PreloadableLazy<GuideProps> | null,
}));

vi.mock('../../lib/apiFetch', () => ({
  apiFetch: mocks.apiFetch,
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string, options?: { defaultValue?: string }) => options?.defaultValue ?? key }),
}));

vi.mock('../../context/ApiContext', () => ({
  useApi: () => mocks.api,
}));

vi.mock('../../context/BotsContext', () => ({
  useBots: () => ({
    mainBot: {
      handle: 'main',
      display_name: 'Vibey',
      avatar: null,
      role: '',
      agent_name: 'vibey',
      session_id: 'ses_main',
      builtin: true,
      hide_details: true,
    },
    mainBotUnavailable: null,
    displayName: (bot: { display_name: string }) => bot.display_name,
  }),
}));

vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    capabilities: { can_manage_instance: true },
  }),
}));

vi.mock('../../context/NewSessionSheetContext', () => ({
  useOpenNewSessionSheet: () => undefined,
}));

vi.mock('../../context/WorkbenchProjectsContext', () => ({
  useWorkbenchProjectsTree: () => ({ projects: [] }),
}));

vi.mock('../../lib/native', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/native')>()),
  reportNativePageReloadReason: mocks.reportNativePageReloadReason,
}));

vi.mock('../../routePages', () => ({
  LazyHomeGuide: Object.assign(
    (props: GuideProps) => mocks.activeLazyHomeGuide!(props),
    {
      preload: () => mocks.activeLazyHomeGuide!.preload(),
      reset: () => mocks.activeLazyHomeGuide!.reset(),
    },
  ),
}));

vi.mock('../workbench/AgentRoutePicker', () => ({
  AgentRoutePicker: () => <div data-testid="route-picker" />,
}));

vi.mock('../workbench/Composer', () => ({
  Composer: ({ ref, ...props }: ComposerProps & { ref?: React.Ref<unknown> }) => {
    mocks.composerProps = props;
    useImperativeHandle(ref, () => ({ setDraft: mocks.setDraft }));
    return <div data-testid="home-composer" />;
  },
}));

vi.mock('./HomeAsks', () => ({
  HomeAsks: ({ onAsk }: { onAsk: (ask: string) => void }) => <button type="button" data-testid="home-asks" onClick={() => onAsk('a suggestion')} />,
}));

vi.mock('./homeCopy', () => ({
  useHomeAsks: () => [],
}));

vi.mock('./HomeGreeting', () => ({
  HomeGreeting: () => <div data-testid="home-greeting" />,
}));

vi.mock('./useNoModel', () => ({ useNoModel: () => false }));
vi.mock('../workbench/bots/usePartnerRoute', () => ({
  usePartnerRoute: () => ({
    agent: null,
    session: null,
    saving: false,
    change: vi.fn(),
  }),
}));

import { RouteSurfaceActiveContext } from '../../lib/routeSurfaceActivity';
import { MainBotHome } from './MainBotHome';

const ThrowingGuide = () => {
  throw new Error('non-chunk render bug');
};

beforeEach(() => {
  mocks.loadHomeGuide.mockReset();
  mocks.reportNativePageReloadReason.mockReset();
  mocks.apiFetch.mockReset();
  mocks.composerProps = null;
  mocks.activeLazyHomeGuide = preloadableLazy(() => mocks.loadHomeGuide());
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('MainBotHome LazyHomeGuide chunk-load recovery', () => {
  it('shows compact inline localized Reload fallback on chunk load failure and guards double reload clicks', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    const reload = vi.fn();
    const originalLocation = window.location;
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...originalLocation, reload },
    });

    mocks.loadHomeGuide.mockRejectedValueOnce(
      new TypeError('Failed to fetch dynamically imported module: HomeGuide.js'),
    );

    try {
      render(
        <MemoryRouter initialEntries={['/']}>
          <RouteSurfaceActiveContext.Provider value>
            <MainBotHome />
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>,
      );

      const alert = await screen.findByRole('alert');
      expect(alert.textContent).toContain('errorBoundary.chunkLoadTitle');
      expect(alert.textContent).toContain('errorBoundary.chunkLoadBody');
      expect(screen.queryByRole('button', { name: 'errorBoundary.retry' })).toBeNull();
      expect(screen.getByTestId('home-composer')).toBeTruthy();

      const reloadButton = screen.getByRole('button', { name: 'errorBoundary.reload' });
      fireEvent.click(reloadButton);

      expect(mocks.reportNativePageReloadReason).toHaveBeenCalledTimes(1);
      expect(mocks.reportNativePageReloadReason).toHaveBeenCalledWith('error_reload');
      expect(reload).toHaveBeenCalledTimes(1);

      const reloadingButton = screen.getByRole('button', { name: 'errorBoundary.reloading' });
      expect((reloadingButton as HTMLButtonElement).disabled).toBe(true);
      expect(reloadingButton.getAttribute('aria-busy')).toBe('true');

      // Guard against repeat clicks while reload is already in flight.
      fireEvent.click(reloadingButton);
      expect(mocks.reportNativePageReloadReason).toHaveBeenCalledTimes(1);
      expect(reload).toHaveBeenCalledTimes(1);
    } finally {
      Object.defineProperty(window, 'location', {
        configurable: true,
        value: originalLocation,
      });
      consoleError.mockRestore();
    }
  });

  it('shows inline Reload fallback on Safari dynamic-import chunk failure wording', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    mocks.loadHomeGuide.mockRejectedValueOnce(new TypeError('Importing a module script failed.'));

    try {
      render(
        <MemoryRouter initialEntries={['/']}>
          <RouteSurfaceActiveContext.Provider value>
            <MainBotHome />
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>,
      );

      const alert = await screen.findByRole('alert');
      expect(alert.textContent).toContain('errorBoundary.chunkLoadTitle');
      expect(screen.getByRole('button', { name: 'errorBoundary.reload' })).toBeTruthy();
      expect(screen.queryByRole('button', { name: 'errorBoundary.retry' })).toBeNull();
    } finally {
      consoleError.mockRestore();
    }
  });

  it('keeps non-chunk HomeGuide errors silent while leaving the home usable', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    mocks.loadHomeGuide.mockResolvedValueOnce(ThrowingGuide);

    try {
      render(
        <MemoryRouter initialEntries={['/']}>
          <RouteSurfaceActiveContext.Provider value>
            <MainBotHome />
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>,
      );

      await waitFor(() => expect(mocks.loadHomeGuide).toHaveBeenCalledTimes(1));
      expect(screen.queryByRole('alert')).toBeNull();
      expect(screen.getByTestId('home-greeting')).toBeTruthy();
      expect(screen.getByTestId('home-composer')).toBeTruthy();
    } finally {
      consoleError.mockRestore();
    }
  });

  it('passes no readHeldRevisions to Composer and posts exact today bodies for typed and spoken sends (no held_revision)', async () => {
    mocks.loadHomeGuide.mockResolvedValueOnce(() => null);
    mocks.apiFetch.mockResolvedValue(new Response(JSON.stringify({ id: 'msg_home_1' }), { status: 200 }));

    render(
      <MemoryRouter initialEntries={['/']}>
        <RouteSurfaceActiveContext.Provider value>
          <MainBotHome />
        </RouteSurfaceActiveContext.Provider>
      </MemoryRouter>,
    );

    expect(mocks.composerProps).not.toBeNull();
    expect(mocks.composerProps!.readHeldRevisions).toBeUndefined();

    // Typed send -> exact body { text } without held_revision.
    await expect(mocks.composerProps!.onSend('Hello main', [], undefined, undefined)).resolves.toBe(true);
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);
    expect(JSON.parse((mocks.apiFetch.mock.calls[0][1] as { body: string }).body)).toEqual({
      text: 'Hello main',
    });

    // Spoken send -> exact body { text, metadata: { input: 'voice' } } without held_revision.
    mocks.apiFetch.mockClear();
    mocks.apiFetch.mockResolvedValue(new Response(JSON.stringify({ id: 'msg_home_2' }), { status: 200 }));
    await expect(
      mocks.composerProps!.onSend('Spoken home', [], undefined, { input: 'voice' }),
    ).resolves.toBe(true);
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);
    expect(JSON.parse((mocks.apiFetch.mock.calls[0][1] as { body: string }).body)).toEqual({
      text: 'Spoken home',
      metadata: { input: 'voice' },
    });
  });

  it('takes no suggestion while a message is on its way, whose words may come back into the box', async () => {
    mocks.setDraft.mockReset();
    mocks.loadHomeGuide.mockResolvedValueOnce(() => null);
    let answer!: (response: Response) => void;
    mocks.apiFetch.mockReturnValue(new Promise<Response>((resolve) => { answer = resolve; }));
    render(
      <MemoryRouter initialEntries={['/']}>
        <RouteSurfaceActiveContext.Provider value><MainBotHome /></RouteSurfaceActiveContext.Provider>
      </MemoryRouter>,
    );
    let sending!: Promise<unknown>;
    act(() => { sending = Promise.resolve(mocks.composerProps!.onSend('Hello main')); });
    fireEvent.click(screen.getByTestId('home-asks'));
    expect(mocks.setDraft).not.toHaveBeenCalled();
    await act(async () => {
      answer(Response.json({ error: 'bad_request_shape' }, { status: 400 }));
      await sending;
    });
    fireEvent.click(screen.getByTestId('home-asks'));
    expect(mocks.setDraft).toHaveBeenCalledWith('a suggestion');
  });

  it.each([
    [{ error: 'bad_request_shape' }, undefined, 'chat.compose.sendFailed'],
    [null, undefined, 'chat.compose.sendFailed'],
    [{ error: { code: 'x_y', message: 'The file is too large.' } }, { input: 'voice' }, 'The file is too large.'],
    // The card of a spoken message says it itself.
    [{ error: 'bad_request_shape' }, { input: 'voice' }, null],
  ])('says in words that a message was refused, never the name the program has for it: %j %j', async (body, metadata, words) => {
    mocks.loadHomeGuide.mockResolvedValueOnce(() => null);
    mocks.apiFetch.mockResolvedValue(body ? Response.json(body, { status: 400 }) : new Response('<html>', { status: 404 }));
    render(
      <MemoryRouter initialEntries={['/']}>
        <RouteSurfaceActiveContext.Provider value><MainBotHome /></RouteSurfaceActiveContext.Provider>
      </MemoryRouter>,
    );
    await act(async () => {
      await expect(mocks.composerProps!.onSend('Hello main', [], undefined, metadata)).resolves.toBe(false);
    });
    expect(screen.queryByRole('alert')?.textContent ?? null).toBe(words);
  });
});
