# Configured ACP runtime adapter

`modules.agents.acp.agent.ConfiguredAcpAgent(controller, *, backend_id, argv)` is one long-lived adapter per registered backend. `name` is the immutable backend ID. Pass the validated argument vector as a tuple; no shell splitting, installation or authentication takes place here.

## Controller contract

- Admit ordinary `AgentRequest`s through the existing per-runtime-key Turn gate. There is no steering method: subsequent messages remain in the normal queue. `handle_message` renders attachments/metadata at send and settles through the shared output API. `handle_stop` applies to the current prompt; the controller owns prewrite cancellation and queue release.
- `await renew_runtime(argv, config_save=True)` adopts a changed command for subsequent turns; saving identical argv does not disturb any process. Without `config_save`, explicitly renew the generation even for unchanged argv. This does not interrupt running work.
- Sweep with `await evict_idle_transports(idle_timeout_seconds)`; `await reap_runtime_generations()` sweeps only stale generations. Both use the same durable ownership snapshots, activity check, retirement reservation and final recheck as Antigravity.
- `await shutdown_runtime(settle_reason="backend_refresh")` disables this adapter, drains its processes and settles interrupted turns as teardown. Do not reuse it on re-enable. `end_session(base_session_id)`, `clear_sessions(session_key)`, `release_native_runtime(request)` and `prepare_resume_binding(...)` release the appropriate live bindings. Killing a transport never calls `session/close` to delete the peer's conversation.
- Reconnect by public-session binding using `session/resume`, or `session/load` with no live output listener installed. Failure of an advertised method fails the turn; it is not permission to send the prompt to a new native. Only a peer lacking both methods gets a bounded transcript on a fresh native. First prompts on new native conversations also carry the ordinary Avibe instructions, not vendor rule files.
- Session-stable caller authority participates in process reuse. Per-turn Run, author and input IDs are not inherited. The public Session ID is authoritative; an ACP process cannot know a newly allocated native ID at spawn.

## Live reconciliation receipt

After committing a Settings mutation, call `await vibe.internal_client.reconcile_agent_backends([id])` once. The body of a `200` reply is `{ok: true, backends: [id], states: {id: state}}`. For configured IDs `restarted` means an enabled definition is registered or renewed (not that a process was launched); `disabled` means the disabled definition was applied; `absent` confirms removal, including idempotent removal when the row was already gone. These states never substitute a built-in backend. `InternalServerUnavailable` means IPC is unavailable, not proof that the service is stopped. A lost reply or expired controller receipt deadline is `502/backend_reconcile_unacknowledged`; a reachable controller without its runtime is `503/backend_runtime_unavailable`. Neither confirms application. Do not replay the mutation or launch a fallback.

Configured retirement allows 7 s for interrupt and 14 s to join all owned sessions concurrently, including a close already in flight. Each peer gets 1 s after EOF and 1 s after TERM before escalation; the remaining drain budget covers identity-checked reaping and terminal settlement. Controller shutdown drains all configured adapters concurrently (17 s thread-side limit). The controller bounds the entire configured reconcile request, including contention, at 26 s, inside the default 30 s IPC read timeout. An expired wait never releases ownership of an unfinished reap.

## Recovery after controller loss

Before a configured peer starts, the service lock holder atomically records its immutable backend ID and the fingerprint of its fresh process marker. Once spawned, the same receipt gains PID and OS birth time. Receipts are private under the instance state directory and contain no command, raw marker, prompt, or environment. A failed receipt write prevents launch. A close retains the receipt until identity-checked process cleanup is confirmed.

After readiness, the joined maintenance worker inspects up to 32 directory entries and attempts one stale receipt per pass, independent of the settings registry. Unconfirmed or unreadable receipts survive for retry, including after definition deletion. A pending prior receipt prevents a new spawn for that backend only. This identifies service-owned peers and their identifiable descendants, not unrelated same-user processes; PID or group number alone is never proof. No receipts are synthesized for processes launched by older builds.

## Registration contract

`modules.agents.acp.models.parse_model_catalog(session_payload)` returns ordered `{id, label, reasoning_efforts?}` rows. IDs are wire values. Only the current model gets observed effort choices; omission means not observed. An empty list means no model menu. Runtime validates the requested model and effort against the actual peer and, for modern options, its returned selection; the registration receipt is not a promise about a later launch. With no advertised model and no requested model Avibe does not send a model RPC. Native fork/import, Bots, vendor installation and sign-in remain outside this adapter.
