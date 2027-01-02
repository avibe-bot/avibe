import { createContext, useContext } from 'react';

import type { InstanceCapabilities } from './ApiContext';
import type { InstanceKind, InstanceRole } from '../lib/sessionInfo';
import { DENIED_INSTANCE_CAPABILITIES } from '../lib/sessionInfo';

export interface InstanceAuthorizationValue {
  remote: boolean;
  instanceKind: InstanceKind | null;
  instanceRole: InstanceRole | null;
  capabilities: InstanceCapabilities;
  /** Whether the Avibe is the reader's own, not one they were given a role on; absent while it is not known. */
  ownsInstance?: boolean;
  // The principal this reader's Chat rows are written as, straight from
  // ``/api/session`` -- ``local`` for a direct loopback browser, ``remote:<sub>``
  // for a Cloud session, absent for anything else (a LAN setup host, say).
  // Compared against a row's ``author_id`` to recognise the reader's own rows.
  readerPrincipal?: string | null;
  /** Fixed-label digest of this Avibe's instance_id (``local`` for direct loopback, absent on LAN setup hosts). */
  homeMark?: string | null;
  // True while this is the last confirmed outcome replayed on a cold start and
  // the guard's first check has not answered yet. Capabilities may be stale in
  // either direction, so nothing may treat a denial as final: redirect away
  // only once this is false.
  provisional?: boolean;
  /** True when `/api/session` reports `revise_latest: true` (default false when absent). */
  reviseLatest?: boolean;
  /** True when `/api/session` reports `letters: true` (default false when absent). */
  letters?: boolean;
}

export const InstanceAuthorizationContext = createContext<InstanceAuthorizationValue>({
  remote: false,
  instanceKind: null,
  instanceRole: null,
  capabilities: DENIED_INSTANCE_CAPABILITIES,
  reviseLatest: false,
  letters: false,
});

export const useInstanceAuthorization = () => useContext(InstanceAuthorizationContext);
