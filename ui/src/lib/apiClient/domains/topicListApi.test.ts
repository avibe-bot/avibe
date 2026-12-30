import { afterEach, describe, expect, it, vi } from 'vitest';

import { apiFetch } from '../../apiFetch';
import { createApiTransport } from '../transport';
import { createTopicListApi } from './topicListApi';

// The wire of the one list of topics: the addresses, the bodies, and which refusals
// the reader is told about.

vi.mock('../../apiFetch', () => ({ apiFetch: vi.fn() }));
const fetched = vi.mocked(apiFetch);
const answers = (status: number, body: unknown) => fetched.mockResolvedValueOnce(new Response(JSON.stringify(body), { status }));

function client() {
  const showToast = vi.fn();
  const t = ((key: string) => key) as never;
  return { api: createTopicListApi(createApiTransport({ showToast, tRef: { current: t } })), showToast };
}
const sent = () => fetched.mock.calls.map(([path, init]) => [
  decodeURIComponent(String(path)), init?.method ?? 'GET', init?.body ? JSON.parse(String(init.body)) : undefined,
]);

afterEach(() => { vi.clearAllMocks(); vi.restoreAllMocks(); });

describe('the reads', () => {
  it('name every place with its length, and page on from an opaque key', async () => {
    const { api } = client();
    answers(200, {});
    answers(200, {});
    answers(200, { rows: [], next: null });
    answers(200, {
      rows: [
        {
          id: 'topk7m2x9qf4c',
          title: 'Voice',
          pinned: false,
          sorted_at: '2026-12-27T00:00:00Z',
          partner: 'main',
          agent_backend: null,
        },
      ],
    });
    answers(200, { row: { id: 's 1' } });
    await api.readTopicList([{ place: null, length: 5 }, { place: 'proj_a', length: 48 }]);
    await api.readTopicPage({ place: null, cursor: 'WyJyb290Il0=', limit: 30 });
    expect(await api.readPartnerTopicsPage({ partner: 'research', cursor: 'Y3Vy', limit: 3 })).toEqual({
      rows: [],
      next: null,
    });
    expect(await api.searchTopicList({ q: 'Voice', limit: 12, exclude: 'ses_cur' })).toEqual({
      rows: [
        {
          id: 'topk7m2x9qf4c',
          title: 'Voice',
          pinned: false,
          sorted_at: '2026-12-27T00:00:00Z',
          partner: 'main',
          agent_backend: null,
        },
      ],
    });
    expect(await api.readTopicRow('s 1')).toEqual({ id: 's 1' });
    expect(sent().map(([path]) => path)).toEqual([
      '/api/topic-list?open=root:5&open=proj_a:48',
      '/api/topic-list/page?place=root&cursor=WyJyb290Il0=&limit=30',
      '/api/topic-list/page?partner=research&cursor=Y3Vy&limit=3',
      '/api/topic-list/search?q=Voice&limit=12&exclude=ses_cur',
      '/api/topic-list/row/s 1',
    ]);
  });

  it('take "not in this list" as an answer, and the switch being off as no incident', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const { api, showToast } = client();
    answers(404, { code: 'not_found' });
    expect(await api.readTopicRow('gone')).toBeNull();
    answers(409, { code: 'topic_list_disabled' });
    await expect(api.readTopicList([])).rejects.toMatchObject({ code: 'topic_list_disabled' });
    answers(409, { code: 'topic_list_disabled' });
    await expect(api.readPartnerTopicsPage({ partner: 'main' })).rejects.toMatchObject({
      code: 'topic_list_disabled',
      status: 409,
    });
    answers(409, { code: 'topic_list_disabled' });
    await expect(api.searchTopicList({ q: 'a' })).rejects.toMatchObject({ code: 'topic_list_disabled', status: 409 });
    answers(409, { code: 'topic_list_disabled' });
    await expect(api.readTopicRow('s')).rejects.toMatchObject({ code: 'topic_list_disabled', status: 409 });
    expect(showToast).not.toHaveBeenCalled();
    // Initial reads whose surfaces render failure in place reject quietly on 500 without a corner toast.
    answers(500, { error: 'internal' });
    await expect(api.readTopicList([])).rejects.toMatchObject({ status: 500 });
    answers(500, { error: 'internal' });
    await expect(api.readTopicPage({ place: null, limit: 30 })).rejects.toMatchObject({ status: 500 });
    answers(500, { error: 'internal' });
    await expect(api.readPartnerTopicsPage({ partner: 'main' })).rejects.toMatchObject({ status: 500 });
    expect(showToast).not.toHaveBeenCalled();
    // Cursor-based pagination still toasts on 500 because load-more appends have no inline error state.
    answers(500, { error: 'internal' });
    await expect(api.readTopicPage({ place: null, cursor: 'cur_1', limit: 30 })).rejects.toMatchObject({ status: 500 });
    answers(500, { error: 'internal' });
    await expect(api.readPartnerTopicsPage({ partner: 'main', cursor: 'cur_1' })).rejects.toMatchObject({ status: 500 });
    expect(showToast).toHaveBeenCalledTimes(2);
  });
});

describe('a move', () => {
  it('sends the place alone, null for the root, and the yes only when it was given', async () => {
    const { api } = client();
    answers(200, { row: { id: 's', project_id: null } });
    answers(200, { row: { id: 's', project_id: 'proj_b' } });
    expect(await api.moveSession('s', null)).toEqual({ id: 's', project_id: null });
    await api.moveSession('s', 'proj_b', { confirmShared: true });
    expect(sent()).toEqual([
      ['/api/sessions/s', 'PATCH', { project_id: null }],
      ['/api/sessions/s', 'PATCH', { project_id: 'proj_b', confirm_shared: true }],
    ]);
  });

  it.each([
    ['asks, and says nothing, for a shared project', 409, 'project_shared', null],
    ['an archived project', 409, 'project_archived', 'errors.move_project_archived'],
    ['a chat that cannot be moved', 409, 'not_in_list', 'errors.not_in_list'],
    ['a project that is gone', 404, 'not_found', 'errors.move_refused'],
    ['a reader without the right to it', 403, 'forbidden', 'errors.move_refused'],
    ['a refusal without a line of its own', 409, 'anchor_conflict', 'errors.move_refused'],
    ['a server that cannot answer now', 503, 'unavailable', 'errors.move_failed'],
  ])('is refused in words about a move: %s', async (_what, status, code, told) => {
    const { api, showToast } = client();
    answers(status, { code });
    await expect(api.moveSession('s', 'proj_b')).rejects.toMatchObject({ code, status });
    expect(showToast.mock.calls.map(([message]) => message)).toEqual(told ? [told] : []);
  });

  it('says so when it never reached the server', async () => {
    const { api, showToast } = client();
    fetched.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    await expect(api.moveSession('s', null)).rejects.toThrow('Failed to fetch');
    expect(showToast.mock.calls.map(([message]) => message)).toEqual(['errors.move_failed']);
  });
});
