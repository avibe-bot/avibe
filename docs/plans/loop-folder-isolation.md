# A user folder must not hold a shared event loop

## Contract

A permission dialog, disconnected drive or suspended filesystem must not prevent a chat in another folder or an unrelated HTTP request from completing. The reservation is for the lifetime of the actual operation, **not** its caller. Bound pure reads with `core.folder_health`; a timeout is not evidence that a directory, key or model is absent. Do not abandon transactions or hold a database writer across folder work. Preserve authorization and use existing notification delivery.

## How to check

The first pass scanned 1,193 Python files (controller, adapters, UI server, storage and config), walking from async functions into synchronous callees. Names alone are imprecise: `resolve` may select a model, `open` may create a session, and a callback may run in an executor. Inspect the callers, including argument evaluation before offload. Recheck with Python audit events and explicit metadata probes in isolated tests. No real user profiles are needed. The following is a lower bound at `ae25d570`, not a count of incidents or a claim of full coverage.

`guard_loop_folders(project, ...)` registers the actual roots used by a scenario. It observes running loops including the ASGI test client's thread. The fixture checks at teardown, so a best-effort fallback cannot conceal a regression. Exceptions must have a function and reason in one list. The guard only covers exercised Python paths. Native libraries, descriptor-relative paths without a recorded parent, aliases not registered by the test, and subprocesses need separate checks. Include the guard when adding a new user-folder scenario.

## Work list by triggering operation

- Automatic migration scan: #7311 bounds the entire read, including discovery. A timeout fails the look, never returns a successful empty inventory. Recheck that the project and native home remain off the loop.
- Import and switch: four project enumerations in `apply_native_migration`, one in `_native_config_blocks_launch`; cleanup planning/verification and actual journaled edits are two separate hazards even after fixing discovery. The test trace includes `_verify`, `write_atomic`, `apply` and file removal. Per-project partial results must not authorize destructive work. Separately, a Watch seeing `FolderTimeout` during either cwd check must defer within its lifetime, not lose its task.
- Current directory, directory change, Claude and Codex agent discovery: four IM paths. Cover both metadata and contents; a late probe may neither start creating a directory nor change saved settings.
- Inbound attachment publication: check lease creation, streaming and final metadata registration; no filesystem lookup under the SQLite writer.
- Show Pages: guard directory/scaffold creation, workspace reads and icon selection in the ASGI server. A client trace reached `ensure_show_page_dir` and `_write_default_runtime_files` directly on the loop. A synchronous compatibility route normally runs in a pool; inspect the async routes, not only the route declarations.
- Direct backend inventory: `has_served_directory` resolves cwd on the loop; also inspect each native identity reader and project configuration layer. Claude setup checks/creates its working directory before launching the control client.
- Other candidates to verify separately: Codex generated images, project base normalization during scheduled notices, Skill target identity, native profile and CLI probes in the auth and launch paths. Verify owner-only alerts with a stalled probe and test subscriptions, not by mounting an unresponsive disk on a working machine.

## Adjacent Model Hub RPCs

None of the five reads a project database or enumerates project folders. `list_events` locks and reads the instance event log. `preview_agent_chain`, `get_agent_chain` and `get_agent_chains` read Hub config and can run the native-source readiness override (CLI lookup, Claude settings, Codex auth/config) depending on the configured sources. The plural form can also consult the instance's default Agent. `get_opencode_public_models` projects Hub config, not the project's OpenCode files; it shares the unavailable-source filter. Handle the shared readiness logic at its owner rather than moving loop-owned recovery state wholesale to a worker.
