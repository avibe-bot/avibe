// Gated Session tool-row rewrite link for Information cocoon simple mode.
// HARD RULE: when the feature is off, in scripts mode, incomplete, out of scope,
// or viewed by a non-owner, ZERO HTTP requests are issued from the chat page.
// Lookups run lazily only for rendered tool rows inside an expanded activity
// panel, are deduplicated per open Session in memory (metadata only, never
// bodies), and abort cleanly when leaving the Session.
import React, { createContext, useContext, useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { ArrowUpRight, Sparkles } from 'lucide-react';

import { useApi } from '@/context/ApiContext';
import {
  isSimpleSourceFilterActiveForSession,
  isSimpleSourceFilterActiveForStatus,
  normalizeSimpleRewriteTool,
  onSourceFilterStatusChanged,
  sourceFilterLogApi,
  type SourceFilterSimpleTool,
  type SourceFilterStatus,
} from '../settings/experimental/sourceFilterApi';

export type RewriteMatchView = {
  entryId: string;
  match: 'exact' | 'approximate';
};

type LookupParams = {
  tool: SourceFilterSimpleTool;
  callRef?: string;
  at?: string;
};

type RewriteStore = {
  enabled: boolean;
  sessionId: string | null;
  getCached: (key: string) => RewriteMatchView | null | undefined;
  lookup: (key: string, params: LookupParams) => Promise<RewriteMatchView | null>;
  dispose: () => void;
};

const DISABLED_STORE: RewriteStore = {
  enabled: false,
  sessionId: null,
  getCached: () => undefined,
  lookup: async () => null,
  dispose: () => {},
};

function createRewriteStore(sessionId: string): RewriteStore {
  const settled = new Map<string, RewriteMatchView | null>();
  const inFlight = new Map<string, Promise<RewriteMatchView | null>>();
  let controller = new AbortController();

  return {
    enabled: true,
    sessionId,
    getCached: (key) => settled.get(key),
    lookup: async (key, params) => {
      if (settled.has(key)) return settled.get(key) ?? null;
      const existing = inFlight.get(key);
      if (existing) return existing;

      if (controller.signal.aborted) {
        controller = new AbortController();
      }
      const signal = controller.signal;
      const request = sourceFilterLogApi
        .byCall({
          sessionId,
          callRef: params.callRef,
          tool: params.tool,
          at: params.at,
          signal,
        })
        .then((result): RewriteMatchView | null => {
          const entry = result.entry;
          const match = result.match;
          const view: RewriteMatchView | null = (
            entry
            && entry.outcome === 'rewritten'
            && (match === 'exact' || match === 'approximate')
          )
            ? { entryId: entry.id, match }
            : null;
          if (!signal.aborted) settled.set(key, view);
          return view;
        })
        .catch(() => null)
        .finally(() => {
          inFlight.delete(key);
        });

      inFlight.set(key, request);
      return request;
    },
    dispose: () => {
      controller.abort();
      inFlight.clear();
    },
  };
}

const ToolRewriteContext = createContext<RewriteStore>(DISABLED_STORE);

type LiveGateUpdate =
  | { kind: 'config'; base: unknown; value: unknown }
  | { kind: 'status'; base: unknown; value: SourceFilterStatus };

export const ToolRewriteProvider: React.FC<{
  bootstrapConfig: unknown;
  isOwner: boolean;
  sessionId: string | null;
  children: React.ReactNode;
}> = ({ bootstrapConfig, isOwner, sessionId, children }) => {
  const api = useApi();
  const [liveUpdate, setLiveUpdate] = useState<LiveGateUpdate | null>(null);

  useEffect(() => {
    const unsubs: (() => void)[] = [];
    if (typeof api?.onConfigChanged === 'function') {
      unsubs.push(
        api.onConfigChanged((nextConfig) => {
          setLiveUpdate({ kind: 'config', base: bootstrapConfig, value: nextConfig });
        }),
      );
    }
    unsubs.push(
      onSourceFilterStatusChanged((nextStatus) => {
        setLiveUpdate({ kind: 'status', base: bootstrapConfig, value: nextStatus });
      }),
    );
    return () => {
      for (const unsub of unsubs) unsub();
    };
  }, [api, bootstrapConfig]);

  const active = useMemo(() => {
    if (!isOwner || !sessionId) return false;
    if (liveUpdate && liveUpdate.base === bootstrapConfig) {
      return liveUpdate.kind === 'status'
        ? isSimpleSourceFilterActiveForStatus(liveUpdate.value, sessionId)
        : isSimpleSourceFilterActiveForSession(liveUpdate.value, sessionId);
    }
    return isSimpleSourceFilterActiveForSession(bootstrapConfig, sessionId);
  }, [bootstrapConfig, isOwner, liveUpdate, sessionId]);

  const store = useMemo<RewriteStore>(
    () => (active && sessionId ? createRewriteStore(sessionId) : DISABLED_STORE),
    [active, sessionId],
  );

  useEffect(() => () => store.dispose(), [store]);

  return (
    <ToolRewriteContext.Provider value={store}>
      {children}
    </ToolRewriteContext.Provider>
  );
};

export const ToolRewriteLink: React.FC<{
  tool: string | null | undefined;
  callRef?: string | null;
  at?: string | null;
  /** Skip lookup while a tool call has not finished yet. */
  skip?: boolean;
}> = ({ tool, callRef, at, skip = false }) => {
  const { t } = useTranslation();
  const store = useContext(ToolRewriteContext);
  const simpleTool = normalizeSimpleRewriteTool(tool);
  const trimmedCallRef = callRef?.trim() || undefined;
  const trimmedAt = at?.trim() || undefined;
  const canQuery = Boolean(
    store.enabled
    && store.sessionId
    && !skip
    && simpleTool
    && (trimmedCallRef || trimmedAt),
  );
  const cacheKey = canQuery && simpleTool
    ? `${store.sessionId}|${simpleTool}|${trimmedCallRef ?? ''}|${trimmedAt ?? ''}`
    : '';

  const [resolved, setResolved] = useState<{ key: string; view: RewriteMatchView | null } | null>(null);

  useEffect(() => {
    if (!canQuery || !simpleTool || !cacheKey) return;
    let cancelled = false;
    void store.lookup(cacheKey, {
      tool: simpleTool,
      callRef: trimmedCallRef,
      at: trimmedAt,
    }).then((view) => {
      if (!cancelled) {
        setResolved({ key: cacheKey, view });
      }
    });
    return () => {
      cancelled = true;
    };
  }, [canQuery, simpleTool, cacheKey, store, trimmedCallRef, trimmedAt]);

  const matchView = !canQuery || !cacheKey
    ? null
    : (resolved?.key === cacheKey ? resolved.view : (store.getCached(cacheKey) ?? null));

  if (!matchView) return null;

  const label = matchView.match === 'approximate'
    ? t('chat.agentActivity.rewrite.approximate')
    : t('chat.agentActivity.rewrite.exact');

  return (
    <div
      className="mx-1.5 mb-1 mt-0.5 flex items-center"
      data-tool-rewrite-match={matchView.match}
    >
      <Link
        to={`/settings/experimental/source-filter/log/${encodeURIComponent(matchView.entryId)}`}
        className="inline-flex min-h-7 items-center gap-1 rounded-md px-1.5 py-0.5 text-[11px] font-medium text-mint-ink transition hover:bg-mint-soft hover:underline"
      >
        <Sparkles className="size-3 shrink-0" aria-hidden="true" />
        <span>{label}</span>
        <ArrowUpRight className="size-3 shrink-0" aria-hidden="true" />
      </Link>
    </div>
  );
};
