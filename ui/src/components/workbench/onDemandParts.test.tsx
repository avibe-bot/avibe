/* @vitest-environment jsdom */
// What stands on the page while a part of it is still on its way, and where it cannot be fetched.
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

const part = vi.hoisted(() => ({ loads: [] as { come: () => void; fail: () => void }[], keptFails: 0 }));
const onItsWay = () => new Promise((resolve, reject) => {
  part.loads.push({ come: () => resolve({}), fail: () => reject(new TypeError('Failed to fetch dynamically imported module')) });
});
vi.mock('../../i18n/surfaceCopy', () => ({ withCopy: async (_: string, load: () => Promise<unknown>) => { await onItsWay(); return load(); } }));
vi.mock('./HostedToolRow', () => ({ HostedToolRow: () => <p>the card</p> }));
vi.mock('./todo/TodoTab', () => ({
  get KeptList() {
    if (part.keptFails-- > 0) throw new TypeError('Failed to fetch dynamically imported module');
    return () => <p>kept messages</p>;
  },
}));

import en from '../../i18n/en.json';
import { groupFromWire } from '../../lib/agentActivity';
import fixture from '../../lib/hostedActivity.fixture.json';
import { ActivityChip } from './AgentActivityGroup';
import { KeptListOnDemand } from './todo/LazyKeptList';

const LINE = 'Web search “foo_bar [a] C:\\x”';
const i18n = createInstance();
void i18n.use(initReactI18next).init({ lng: 'en', resources: { en: { translation: en } }, interpolation: { escapeValue: false } });
const show = (node: React.ReactNode) => act(async () => { render(<MemoryRouter><I18nextProvider i18n={i18n}>{node}</I18nextProvider></MemoryRouter>); });
const steps = () => show(<ActivityChip
  group={groupFromWire({
    id: 'turn', anchor_message_id: 'reply', anchor_position: 'before', open: false, status: 'done', steps: 1, duration_ms: 1000,
    rows: [{ id: 'evt', kind: 'tool_call', text: 'Web search “foo\\_bar \\[a\\] C:\\\\x”', created_at: '2026-10-13T14:02:00Z', hosted: fixture.proxy_x_search }],
  })}
  expanded loading={false} onToggleGroup={() => {}} showToolCalls onToggleTools={() => {}}
/>);

beforeEach(() => { part.loads.length = 0; vi.spyOn(console, 'error').mockImplementation(() => undefined); });
afterEach(() => { cleanup(); vi.restoreAllMocks(); });
const failsTwice = async () => {
  // The load has one quiet second try, a second after the first.
  for (const n of [0, 1]) {
    await waitFor(() => expect(part.loads).toHaveLength(n + 1), { timeout: 3_000 });
    await act(async () => part.loads[n].fail());
  }
};

it('keeps the step as a line of text where its card cannot be fetched, and draws the card the next time', async () => {
  await steps();
  expect(screen.getByText(LINE)).toBeTruthy();
  await failsTwice();
  await waitFor(() => expect(console.error).toHaveBeenCalledWith(expect.stringContaining('ErrorBoundary'), expect.anything(), expect.anything()));
  expect(screen.getByText(LINE)).toBeTruthy();
  cleanup();
  await steps();
  await waitFor(() => expect(part.loads).toHaveLength(3));
  expect(screen.getByText(LINE)).toBeTruthy();
  await act(async () => part.loads[2].come());
  expect(await screen.findByText('the card')).toBeTruthy();
  expect(screen.queryByText(LINE)).toBeNull();
});

it('says that the kept messages could not be read, and brings them on Retry', async () => {
  part.keptFails = 2;
  await show(<KeptListOnDemand />);
  expect((await screen.findByRole('alert', undefined, { timeout: 3_000 })).textContent).toContain(en.todo.keepLoadError);
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: en.common.retry })); });
  expect(await screen.findByText('kept messages')).toBeTruthy();
  expect(screen.queryByRole('alert')).toBeNull();
});
