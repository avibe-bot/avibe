# Information cocoon: Session scope API

Backend contract for the Session selector. The existing hook protocol and script directory remain unchanged;
this changes which Vibey Turns enable the overlay, not what a hook may change.

## Configuration and compatibility

`model_hub.hosted_tools.web_search.source_filter_policy` is an optional object:

```json
{"enabled": true, "scope": "selected", "session_ids": ["sesExample"]}
```

- `scope` is `selected` or `all`. An empty selected list affects no Sessions. Off retains scope and ids.
- Ids are actual Session ids, unique in insertion order; renaming does not change identity. The object is bounded
  to 1,000 ids, each at most 127 ASCII characters in the Session namespace. No title, parent or Agent inheritance.
- When the policy is absent, the released boolean `source_filter: true` becomes enabled/all. Absent/false becomes
  disabled/selected. A settings write materializes the policy; no startup write or database migration is required.
- New readers prefer the policy. A damaged policy disables the experiment, never falls back to the old boolean,
  and does not disable the ordinary hosted tool or discard its executor/service settings.
- The released boolean is a downgrade shadow, emitted as true **only** for enabled/all. Selected/on omits it.
  An older release ignores the policy, so downgrade cannot turn a selected list into global filtering. Its next
  config save may drop the policy; upgrading again then leaves selected filtering off. All/on retains the
  released global behavior. Other hosted-tool fields retain their existing compatibility rules.

## Member-floor HTTP API

The existing `GET /api/settings/experimental/source-filter` retains `dir`, `hooks` and `enabled`. It adds
`scope`, `session_ids`, `selected_sessions`, `selected_count` and `eligible_count`. The selected entries follow
saved id order, including archived, missing and unsupported entries. `eligible_count` counts selectable ids in
that list independently of `enabled`/`scope`; it is not a count of all Sessions in all mode.

`PUT` at the same path accepts a nonempty subset of `enabled`, `scope`, `session_ids` and returns canonical
status. It merges only supplied fields under the existing mutation lock, preserving unrelated configuration.
The toggle saves only `enabled`, a scope switch only `scope`, and a picker commit only `session_ids`.
A new id must be selectable at save time; an already saved inactive id may remain or be removed. Invalid input
returns `invalid_parameter`/400 before any write. The released `{enabled: bool}` client remains accepted.
The UI serializes its writes; simultaneous independent list commits are last-writer-wins, not a merge of drafts.

`GET /api/settings/experimental/source-filter/sessions` accepts:

| Query | Default | Contract |
| --- | --- | --- |
| `q` | empty | Up to 200 characters; Unicode case-folded title substring or ASCII id prefix, literal LIKE metacharacters |
| `include_background` | `false` | `true`/`false` or `1`/`0`; an id match also finds background Sessions without this flag |
| `page` | `1` | Integer 1–1,000,000 |
| `limit` | `50` | Integer 1–100 |

It returns the existing success envelope with `sessions` and `next_page` (number or null), in recent activity,
creation and id descending order. Without a query, only selectable active Vibey Sessions appear. A query can
also return active other-backend or unavailable entries as disabled results. System Sessions (including the
reserved workspace-notice id before visibility repair) and removed Bots are never browse/search candidates;
saved system ids resolve only to an unavailable placeholder with no metadata. Other selected unavailable ids
remain removable through the status response.
A background title alone does not bypass the background filter. Active Bots' permanent Sessions are included.
Selection belongs to the saved list, not to the current query/page.

Each entry has `id`, nullable `title`, `backend`, `agent_name`, `scope_id`, `scope_label`, `platform`,
`last_active_at`, `visibility`, plus:

- `kind`: `project`, `bot`, `im`, `background` or `session`;
- `status`: `active`, `archived` or `unavailable`;
- `selectable`: current eligibility, not whether the entry is selected or the switch is on;
- `inactive_reason`: null, `archived`, `unsupported_backend` or `unavailable`.

Discovery/status require Member or Owner (`can_manage_instance`); Viewers are refused. They expose no messages, workdirs or
credentials. The generic config HTTP projection also removes both policy and legacy shadow below Member,
without changing the persistence serializer or unrelated-save preservation. The existing native UI dispatch
and CSRF boundary are unchanged; the controller is reached through
the existing Model Hub RPC client. Runtime eligibility is an internal boolean predicate, not a Member-only read:
member-owned Turns must still obey the instance's chosen policy.

## Turn boundary

The Vibey router supplies the actual id from its owned `vibey:<session_id>` process scope at first resolution.
An enabled policy must include that id, and its persisted Session must be active, usable and Vibey, not system,
archived, associated with an unusable Agent or removed Bot, or in a disabled scope. A retained archived Agent
follows the existing runtime reference-usability rule; archiving an Agent is not archiving its Sessions. Settings
reads resolve an unpinned Session's current default through the shared routing owner; legacy name-only
references use the routing owner's normalization in both settings and runtime. Dispatch pins the binding before
runtime resolution. Invalid/non-object Agent metadata makes that entry ineligible without aborting a Turn or
other discovery results. Missing context is inactive.
The lookup is off the controller loop, keyed by the one Session id; the predicate returns no Session metadata.

The result is frozen once in `TurnHostedTools.source_filter`. The same value suppresses main-model native search,
wraps web_search/web_fetch, supplies the read/bash wrappers, and controls the existing local recovery marker.
Later hops retain it, even after configuration or lifecycle changes. Next Turns resolve again. New, forked and
Harness child Sessions are not inserted into the list. Detached preview has no Session, performs no lookup,
and does not activate filtering. Existing durable recovery and committed-result replay are unchanged.

## Validation

`tests/test_source_filter_session_scope.py` owns upgrade/downgrade/damage handling, scoped writes and eligibility,
query/pagination/identity rules, the indexed runtime lookup plan, real router/correlation next-Turn freezing and
the HTTP → remote client → in-process controller RPC path with Owner/member/editor/viewer and CSRF checks
(the transport is stubbed). `tests/test_member_management_parity.py` covers generic config read/write response
redaction and persistence across roles. Existing shared
hook and Vibey local-tool tests continue to own execution, progress suppression, failure and recovery behavior.
No scripts, prompts, credentials or installed configuration are modified by implementation tests.
