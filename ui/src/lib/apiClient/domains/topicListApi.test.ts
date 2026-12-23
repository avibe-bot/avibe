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
  const t = ((key: string, options?: { defaultValue?: string }) =>
    (key === 'errors.move_project_archived' ? 'archived, so it cannot go there' : options?.defaultValue ?? key)) as never;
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
    answers(200, { row: { id: 's 1' } });
    await api.readTopicList([{ place: null, length: 5 }, { place: 'proj_a', length: 48 }]);
    await api.readTopicPage({ place: null, cursor: 'WyJyb290Il0=', limit: 30 });
    expect(await api.readTopicRow('s 1')).toEqual({ id: 's 1' });
    expect(sent().map(([path]) => path)).toEqual([
      '/api/topic-list?open=root:5&open=proj_a:48',
      '/api/topic-list/page?place=root&cursor=WyJyb290Il0=&limit=30',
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
    expect(showToast).not.toHaveBeenCalled();
    answers(500, {});
    await expect(api.readTopicList([])).rejects.toThrow();
    expect(showToast).toHaveBeenCalledTimes(1);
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
    ['is a question, not an error, for a shared Project', { code: 'project_shared' }, null],
    ['says why for an archived one, in words about a move', { code: 'project_archived' }, 'archived, so it cannot go there'],
    ['says why when the chat cannot be moved', { code: 'not_in_list', message: 'not movable' }, 'not movable'],
  ])('%s', async (_what, body, told) => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const { api, showToast } = client();
    answers(409, body);
    await expect(api.moveSession('s', 'proj_b')).rejects.toMatchObject({ code: body.code });
    expect(showToast.mock.calls.map(([message]) => message)).toEqual(told ? [told] : []);
  });

  it('says so when it never reached the server', async () => {
    const { api, showToast } = client();
    fetched.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    await expect(api.moveSession('s', null)).rejects.toThrow();
    expect(showToast).toHaveBeenCalledTimes(1);
  });
});
