import type { TopicPlace, TopicSearchParams } from '../../topicList/types';
import type {
  PartnerTopicsPageAnswer,
  TopicListAnswer,
  TopicPageAnswer,
  TopicSearchAnswer,
  TopicWireRow,
} from '../../topicList/wire';
import { selectApiErrorFields } from '../../../context/apiErrorParse';
import { apiFetch } from '../../apiFetch';
import { ApiError, type ApiTransport } from '../transport';

/** The switch went off under an open page: an answer, not an incident. */
export const TOPIC_LIST_DISABLED = 'topic_list_disabled';
/** Others can read the target Project; the reader is asked before anything moves. */
export const PROJECT_SHARED = 'project_shared';
/** Why a chat was not moved, in words about a move: the codes are also other
 *  requests' and say something else there, or nothing. */
const MOVE_REFUSALS: Record<string, string | undefined> = {
  project_archived: 'move_project_archived',
  not_in_list: 'not_in_list',
};

const placeParam = (place: TopicPlace): string => place ?? 'root';

// The reads and the move of the one list of topics, all of them behind its switch.
export function createTopicListApi(transport: ApiTransport) {
  const { getJson, requestJson, showToast, tRef } = transport;

  return {
    /** The whole list, with the rows of each place in ``open`` at that length. */
    readTopicList: (open: readonly { place: TopicPlace; length: number }[]): Promise<TopicListAnswer> => {
      const search = new URLSearchParams();
      for (const { place, length } of open) search.append('open', `${placeParam(place)}:${length}`);
      return getJson<TopicListAnswer>(`/api/topic-list?${search}`, {
        expectedCodes: [TOPIC_LIST_DISABLED],
        quiet: true,
      });
    },
    readTopicPage: ({ place, cursor, limit }: {
      place: TopicPlace;
      cursor?: string | null;
      limit: number;
    }): Promise<TopicPageAnswer> => {
      const search = new URLSearchParams({ place: placeParam(place) });
      if (cursor) search.set('cursor', cursor);
      search.set('limit', String(limit));
      return getJson<TopicPageAnswer>(`/api/topic-list/page?${search}`, {
        expectedCodes: [TOPIC_LIST_DISABLED],
        // Initial page reads show an inline error/retry; cursor pagination has none yet.
        quiet: !cursor,
      });
    },
    readPartnerTopicsPage: ({ partner, cursor, limit = 3 }: {
      partner: string;
      cursor?: string | null;
      limit?: number;
    }): Promise<PartnerTopicsPageAnswer> => {
      const search = new URLSearchParams({ partner });
      if (cursor) search.set('cursor', cursor);
      search.set('limit', String(limit));
      return getJson<PartnerTopicsPageAnswer>(`/api/topic-list/page?${search}`, {
        expectedCodes: [TOPIC_LIST_DISABLED],
        // Initial page reads show an inline error/retry; cursor pagination has none yet.
        quiet: !cursor,
      });
    },
    searchTopicList: ({ q, limit, exclude }: TopicSearchParams = {}): Promise<TopicSearchAnswer> => {
      const search = new URLSearchParams();
      if (q) search.set('q', q);
      if (typeof limit === 'number') search.set('limit', String(limit));
      if (exclude) search.set('exclude', exclude);
      const qs = search.toString();
      const path = qs ? `/api/topic-list/search?${qs}` : '/api/topic-list/search';
      return getJson<TopicSearchAnswer>(path, { expectedCodes: [TOPIC_LIST_DISABLED] });
    },
    /** One chat's row; null when it does not belong in the list. A read nobody
     *  asked for by hand, so a failure is not announced. */
    readTopicRow: async (sessionId: string): Promise<TopicWireRow | null> => {
      const path = `/api/topic-list/row/${encodeURIComponent(sessionId)}`;
      const res = await apiFetch(path);
      if (res.status === 404) return null;
      if (!res.ok) {
        const code = selectApiErrorFields(await res.json().catch(() => ({})), '')?.code ?? null;
        throw new ApiError(`Request failed: ${path} (${res.status})`, res.status, code);
      }
      return ((await res.json()) as { row: TopicWireRow }).row;
    },
    /** Rejects with `project_shared` when others can read the target and the reader
     *  has not said yes; every other refusal has been announced when it rejects. */
    moveSession: async (
      sessionId: string,
      place: TopicPlace,
      { confirmShared = false }: { confirmShared?: boolean } = {},
    ): Promise<TopicWireRow> => {
      const path = `/api/sessions/${encodeURIComponent(sessionId)}`;
      let failure: ApiError;
      try {
        const { res, payloadJson } = await requestJson<{ row: TopicWireRow } & { code?: unknown }>(path, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ project_id: place, ...(confirmShared ? { confirm_shared: true } : {}) }),
        }, path, { handleError: false });
        if (res.ok) return payloadJson.row;
        const code = selectApiErrorFields(payloadJson, '')?.code ?? null;
        failure = new ApiError(code ?? `Request failed: ${path} (${res.status})`, res.status, code);
      } catch (error) {
        failure = new ApiError(error instanceof Error ? error.message : String(error), 0, null);
      }
      if (failure.code !== PROJECT_SHARED) {
        const words = MOVE_REFUSALS[failure.code ?? '']
          ?? (failure.status >= 400 && failure.status < 500 ? 'move_refused' : 'move_failed');
        showToast(tRef.current(`errors.${words}`, { defaultValue: failure.message }), 'error');
      }
      throw failure;
    },
  };
}

export type TopicListApi = ReturnType<typeof createTopicListApi>;
