import { apiFetch } from '../../apiFetch';
import {
  classifyShowPageAccessProbe,
  type ShowAccessApplyRequest,
  type ShowAccessApplyResult,
  type ShowAccessSettingsResult,
  type ShowPageAccess,
  type ShowPageAccessProbe,
} from '../../showPageAccess';
import type { ShowPagePayload } from '../../showPageLinks';
import type { ApiTransport } from '../transport';

export function createShowPagesApi(transport: ApiTransport) {
  const {
    getJson,
    readShowPageJson,
    requestJson,
    postJson,
  } = transport;

  return {
    getShowPages: () => getJson('/api/show-pages'),
    getShowPageAccess: (sessionId: string): Promise<ShowPageAccess> =>
      readShowPageJson<ShowPageAccess>(`/api/show-pages/${encodeURIComponent(sessionId)}/access`),
    probeShowPageAccess: async (
      sessionId: string,
      options?: { signal?: AbortSignal },
    ): Promise<ShowPageAccessProbe> => {
      try {
        const response = await apiFetch(
          `/api/show-pages/${encodeURIComponent(sessionId)}/access`,
          options?.signal ? { signal: options.signal } : undefined,
        );
        let payload: unknown;
        try {
          payload = await response.json();
        } catch {
          return { status: 'error', access: null };
        }
        return classifyShowPageAccessProbe(response.status, payload);
      } catch {
        return { status: 'error', access: null };
      }
    },
    getShowAccessSettings: (sessionId: string): Promise<ShowAccessSettingsResult> =>
      postJson<ShowAccessSettingsResult>(
        `/api/show-pages/${encodeURIComponent(sessionId)}/access-settings/read`,
        { page_id: sessionId },
      ),
    applyShowAccess: (
      sessionId: string,
      payload: ShowAccessApplyRequest,
    ): Promise<ShowAccessApplyResult> =>
      postJson<ShowAccessApplyResult>(
        `/api/show-pages/${encodeURIComponent(sessionId)}/access-settings/apply`,
        { page_id: sessionId, ...payload },
      ),
    setShowPageAvailability: (sessionId: string, offline: boolean) =>
      postJson(
        `/api/show-pages/${encodeURIComponent(sessionId)}/availability`,
        { offline },
      ),
    getShowPage: (sessionId: string): Promise<ShowPagePayload> =>
      readShowPageJson<ShowPagePayload>(`/api/show-pages/${encodeURIComponent(sessionId)}`),
    // ``language`` picks the stock page a page starts with; it is read only
    // when this call creates the page.
    ensureShowPage: (sessionId: string, language?: 'zh' | 'en') =>
      postJson(`/api/show-pages/${encodeURIComponent(sessionId)}/ensure`, language ? { language } : {}),
    uploadShowPageIcon: async (sessionId: string, file: File) => {
      // Multipart POST: the server names the on-disk file, so we send only the bytes
      // and a filename hint. `requestJson` adds CSRF + surfaces errors like everything
      // else; letting the browser set the multipart Content-Type/boundary (no JSON).
      const form = new FormData();
      form.append('file', file, file.name);
      const { payloadJson } = await requestJson(
        `/api/show-pages/${encodeURIComponent(sessionId)}/icon`,
        { method: 'POST', body: form },
      );
      return payloadJson;
    },
  };
}

export type ShowPagesApi = ReturnType<typeof createShowPagesApi>;
