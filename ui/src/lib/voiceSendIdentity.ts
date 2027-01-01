// Shared refusal classification and ephemeral refusal handoff between the message send transport
// (`ChatPage`, `BotHold`, `WorkbenchMobileTabBar`) and voice take retry owners (`useHoldToTalk`,
// `PendingVoiceTakes`).
//
// A send whose outcome is uncertain (generic 5xx or a lost connection after the home may already
// have committed the Delivery) keeps its `client_message_id` on the voice take so a later Send
// from the card reuses the exact same id and the server deduplicates it. A certain refusal (4xx,
// an explicitly retired/taken-back Delivery, or a pre-commit 503 rollback) proves nothing was kept
// or that id will be refused for good, so the next attempt uses a fresh `client_message_id`.

import { ApiError } from './apiClient/transport';

export type SendRefusalBody = {
  state?: unknown;
  dispatch_error?: unknown;
  duplicate?: unknown;
  code?: unknown;
  error?: unknown;
} | null | undefined;

/** Whether a failed `POST /api/sessions/<id>/messages` response is a duplicate replay of a
 *  Delivery that already landed and later retired (for example, an unconfirmed row waiting in
 *  `<UnconfirmedRows>` or a delivery stopped/removed after admission). Treating it as a certain
 *  refusal would clear the id and let the next Send duplicate the message. */
export function isRetiredDuplicateReplay(
  status: number | null | undefined,
  body?: SendRefusalBody,
): boolean {
  return status === 409 && body?.duplicate === true && body?.state === 'retired';
}

/** Whether a failed `POST /api/sessions/<id>/messages` response proves the server did not store
 *  the send (or explicitly retired its `client_message_id` for good). */
export function isCertainSendRefusal(
  status: number | null | undefined,
  body?: SendRefusalBody,
): boolean {
  if (typeof status !== 'number' || !Number.isFinite(status)) return false;
  if (isRetiredDuplicateReplay(status, body)) return false;
  if (status < 500) return true;
  if (
    body?.state === 'retired'
    || body?.dispatch_error === 'dispatch_failed'
    || body?.dispatch_error === 'internal_unavailable'
  ) {
    return true;
  }
  // Pre-commit revision reservation rollback (`vibe/ui_server.py`: ReservationFailed -> 503
  // unavailable) and pre-route remote-access auth unavailability never commit a Delivery.
  if (
    status === 503
    && (body?.code === 'unavailable' || body?.error === 'remote_access_authorization_unavailable')
  ) {
    return true;
  }
  return false;
}

const MAX_REFUSED_IDS = 64;
const refusedClientIds = new Set<string>();

/** Records that `clientId` received a certain refusal so the owning voice take clears it before
 *  the next retry. */
export function noteCertainSendRefusal(clientId: string | null | undefined): void {
  if (!clientId) return;
  refusedClientIds.delete(clientId);
  refusedClientIds.add(clientId);
  while (refusedClientIds.size > MAX_REFUSED_IDS) {
    const oldest = refusedClientIds.values().next().value;
    if (oldest === undefined) break;
    refusedClientIds.delete(oldest);
  }
}

/** A voice take's send through the API client: true once the Delivery is stored (a retired duplicate replay was stored
 *  before), false otherwise, after noting a certain refusal of its `client_message_id`. */
export async function sendVoiceTakeMessage(
  send: () => Promise<unknown>,
  metadata: Record<string, unknown>,
): Promise<boolean> {
  try {
    await send();
    return true;
  } catch (err) {
    const clientId = typeof metadata.client_message_id === 'string' ? metadata.client_message_id : undefined;
    if (clientId && err instanceof ApiError) {
      if (isRetiredDuplicateReplay(err.status, err.body)) return true;
      if (isCertainSendRefusal(err.status, err.body)) noteCertainSendRefusal(clientId);
    }
    return false;
  }
}

/** Consumes whether `clientId` was recorded as certainly refused. */
export function consumeCertainSendRefusal(clientId: string | null | undefined): boolean {
  if (!clientId) return false;
  return refusedClientIds.delete(clientId);
}
