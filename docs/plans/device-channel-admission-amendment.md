# Device channel v1: admission, withdrawal and receipt amendment

This amendment to the [device channel contract](device-channel.md) defines what the App may conclude from the following wire responses. None grants owner authority, Health consent or a schedule lease.

| Evidence | Instance rule | App rule |
|---|---|---|
| Workbench document | Set exactly one `X-Avibe-Workbench: 1` on the actual `200 text/html` index or SPA fallback response. The Workbench handler is the only producer. Strip the field from all other outgoing responses, including Show, `/p`, proxies, assets, partial responses and errors. Never derive it from a request header. | Require the mark at the exact trusted primary Workbench URL. Both the captured cached document and its fresh matching response must have it. Keep byte/security-header comparison, no redirects/fallbacks and the navigation-generation fence. A missing mark means **no admission**, not legacy support. |
| Committed bearer is no longer usable | On the canonical endpoint, an authoritative local lookup returns exactly `401 {"ok":false,"code":"unknown_credential"}` for an unrecognized digest or `403 {"ok":false,"code":"link_revoked"}` for a recognized retired credential. Keep existing ingress guards/throttles, no IDs, reasons or timestamps; storage failure is retryable. | Only the exact status/code on the verified binding is final for the exact **known-committed** credential tested. End its withdrawal or discard it on resume. A late reply cannot discard a replacement; a candidate's 401 cannot close an in-flight redeem. Generic auth, ineligibility, outage or unreadable state leaves the credential suspended. |
| Candidate withdrawal | Canonical `DELETE /api/device/v1/link`, candidate bearer and `{code}`: one empty `204` with `Cache-Control: no-store` for **every well-formed pair**, including wrong, unknown, expired or collected pairs. Unknown/mismatched pairs do nothing and allocate nothing. Serialize with redeem. Close an open admission only for its exact candidate challenge and code; revoke only the exact committed candidate. Preserve the active candidate's code association when collecting spent/expired codes. On unreadable state or uncertain commit return retryable `503`, never `204`. | For a valid pair, 204 means that admission cannot commit later and that candidate is inactive. Retry after a lost response. Complete the remaining exact credentials from the detached admission independently; delayed retries cannot revoke a later link on the same registry device. |

## Retained native receipts

Only the canonical `POST /api/device/v1/requests/result` response for the submitted attempt can settle its kept receipt. After authenticating the link, the instance looks up the stored request in that link's management epoch. The App erases the matching kept receipt only for a terminal `{state}` response or one of these exact refusals:

| Status and JSON body | What the instance established |
|---|---|
| `404 {"ok":false,"code":"request_not_found"}` | The request is not visible to this link. An absent ID and an ID belonging to another link are indistinguishable. |
| `409 {"ok":false,"code":"receipt_conflict"}` | The exact attempt and lease match, but a different receipt already settled it. Replaying the same canonical receipt returns its terminal state. |

Any other 404 or 409, including a lease or generation mismatch, leaves the receipt queued for retry. A timeout, unavailable proof or unreadable store establishes neither refusal; never turn one into a terminal acknowledgement.

## Version evidence before using the old schedule bridge

The instance release switch is `core.device_channel_release.SHIPS_V1`, the counterpart of the App's `DeviceChannelRelease.shipsV1`. While false, the instance does not register the channel endpoints, exempt native channel requests from cookie authentication, enroll a bearer, or use channel state in existing Settings and sign-out transactions. The switch PR enables the routes together with `device_channel: 1` in `/api/version`. Legacy Health adoption is unavailable until its old credential consumer is retired. Once a binding has a v1 mark, the App never enables `systemSchedule.*` there again. For a binding with no v1 mark, the only positive legacy evidence is a fresh HTTP 200 JSON object from `/api/version` that contains `current` and has **no** `device_channel` key. A missing Workbench mark, timeout, redirect, malformed response or unknown channel value is not legacy evidence.

A read issued inside the positively verified primary Workbench document, in the App's own content world, using that document's cookies, with no cache and no redirect, counts as the signed-in primary page's fresh uncached version response. The result is usable only for the verified binding and current navigation generation. Native code never fetches `/api/version` itself and never holds the cookie.

## Claim times

Each claim has two UTC RFC 3339 fields and **no bare `expires_at`**:

- `deadline_at` is the request's admission deadline. For a schedule create, it is the earlier of its fire time and 24 hours from creation. Check it immediately before the OS write. If the create may already have run, reconcile it and report the actual outcome. Recovery never authorizes starting an expired effect.
- `lease_expires_at` is the expiry of the lease, not the confirmation deadline. Crossing it does not end the request, change the schedule's sticky token, or invalidate a later receipt for that attempt. It neither extends `deadline_at` nor authorizes repeating the OS effect.

For `alarm.cancel` and `reminder.cancel`, the deadline gates the **first durable native decision to ensure this exact item is absent**, not the OS delete. Under the item's execution slot, check current authority and `now < deadline_at` immediately before writing that removal obligation. A server claim, an in-memory flag, or a failed ledger write is not admission. On recovery, first look for terminal evidence or the same durable obligation. Resume that obligation before applying expiry to new work; do not roll it back or write a second marker. An account lapse pauses use. Recovery never acquires a new owner epoch or restores management of a detached-retained item.

Return `cancelled` only after proving removal or absence, fencing any delayed create that could still land, and durably committing the terminal result. If the deadline passed without prior admission or terminal evidence, return `expired`: **this attempt did not start removal**. That is not proof that the item exists. The instance retains the item's prior `set` or `unknown` state and allows a fresh cancellation generation for the same item and epoch.

These names apply to claims, including recovery claims; they do not rename the expiry on a link code or notification.

## Migrated schedule claims

For a migrated, already-claimed create, `id` is the original `ssr_…` attempt ID; `item_id` is the Agent's original operation ID. Preserve both unchanged in the result: the receipt's `requestId` identifies the attempt and its `operationId` identifies the item. Only a new `dreq_` create uses its request ID as its item ID.
