import { useCallback, useEffect, useRef, useState } from 'react';

import { useApi, type PlatformConnectedAccount } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';

import { useDocumentVisible } from './pageActivity';

const CONNECTED_ACCOUNTS_POLL_MS = 15_000;
const EMPTY_ACCOUNTS: Record<string, PlatformConnectedAccount> = {};

const apiObjectIds = new WeakMap<object, number>();
let nextApiObjectId = 1;

function getApiObjectId(api: unknown): number {
  if (!api || typeof api !== 'object') return 0;
  const existing = apiObjectIds.get(api);
  if (existing !== undefined) return existing;
  const assigned = nextApiObjectId++;
  apiObjectIds.set(api, assigned);
  return assigned;
}

/**
 * Owner-only runtime platform connected-account lookup (`GET /api/platforms/connected-accounts`).
 *
 * Non-owners never fetch and always receive an empty map. Every refresh replaces
 * the whole map so disconnected platforms vanish immediately, and errors or
 * identity switches clear state rather than keeping stale names.
 */
export function usePlatformConnectedAccounts() {
  const api = useApi();
  const visible = useDocumentVisible();
  const { capabilities, remote, instanceKind, instanceRole, readerPrincipal, provisional } =
    useInstanceAuthorization();
  const canManage = capabilities.can_manage_instance === true && !provisional;
  const scopeKey = `${getApiObjectId(api)}:${remote ? 'remote' : 'local'}:${instanceKind ?? ''}:${readerPrincipal ?? ''}:${instanceRole ?? ''}:${canManage ? '1' : '0'}`;

  const [snapshot, setSnapshot] = useState<{
    key: string;
    accounts: Record<string, PlatformConnectedAccount>;
  }>({ key: '', accounts: EMPTY_ACCOUNTS });

  const generationRef = useRef(0);
  const requestIdRef = useRef(0);

  const fetchLatest = useCallback(() => {
    if (!canManage || typeof api.getPlatformConnectedAccounts !== 'function') return;
    const generation = generationRef.current;
    const requestId = ++requestIdRef.current;
    Promise.resolve(api.getPlatformConnectedAccounts())
      .then((next) => {
        if (generation !== generationRef.current || requestId !== requestIdRef.current) return;
        setSnapshot({ key: scopeKey, accounts: next || EMPTY_ACCOUNTS });
      })
      .catch(() => {
        if (generation !== generationRef.current || requestId !== requestIdRef.current) return;
        setSnapshot({ key: scopeKey, accounts: EMPTY_ACCOUNTS });
      });
  }, [api, canManage, scopeKey]);

  useEffect(() => {
    generationRef.current += 1;
    if (!canManage || !visible || typeof api.getPlatformConnectedAccounts !== 'function') return;
    const generation = generationRef.current;
    const read = () => {
      const requestId = ++requestIdRef.current;
      Promise.resolve(api.getPlatformConnectedAccounts())
        .then((next) => {
          if (generation !== generationRef.current || requestId !== requestIdRef.current) return;
          setSnapshot({ key: scopeKey, accounts: next || EMPTY_ACCOUNTS });
        })
        .catch(() => {
          if (generation !== generationRef.current || requestId !== requestIdRef.current) return;
          setSnapshot({ key: scopeKey, accounts: EMPTY_ACCOUNTS });
        });
    };
    read();
    const timer = window.setInterval(read, CONNECTED_ACCOUNTS_POLL_MS);
    return () => {
      generationRef.current += 1;
      window.clearInterval(timer);
    };
  }, [api, canManage, scopeKey, visible]);

  const accounts = canManage && snapshot.key === scopeKey ? snapshot.accounts : EMPTY_ACCOUNTS;

  return { accounts, refresh: fetchLatest };
}
