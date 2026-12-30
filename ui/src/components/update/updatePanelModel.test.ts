import { describe, expect, it } from 'vitest';
import type { VersionInfo } from '../../context/ApiContext';
import type { DesktopUpdateState } from '../../lib/desktopShell';
import { modelFromDesktopRelay, modelFromDesktopState, modelFromRuntime } from './updatePanelModel';
import { activeSelfUpdateBlock, selfUpdateBlockFromUpgradeResult } from './versions';
// Copied from tests/fixtures/windows_pip_self_update.json on backend PR #4894.
import windowsPipFixture from './__fixtures__/windows_pip_self_update.json';

const quiet = { requesting: false, error: null, timedOut: false, disconnected: false };
const relay = (info: Partial<VersionInfo>): VersionInfo => ({
  current: '3.2.6', latest: null, has_update: false, error: null, managed_by: 'desktop',
  phase: 'current', desktop_version: '3.2.6', prereleases: false, checked_at: '2026-11-13T07:00:00Z', ...info,
});
const receipt = (phase: 'completed' | 'failed', target: string, updatedAt: string) => ({
  request_id: 'request-1', target, phase, progress: null, error_code: null, updated_at: updatedAt,
});

describe('a settled remote request on a desktop-managed host', () => {
  it('gives way to a newer release the host offers after installing the last one', () => {
    // The shell keeps the terminal receipt across later checks.
    const model = modelFromDesktopRelay(relay({
      phase: 'available', latest: '3.2.8', has_update: true, checked_at: '2026-11-13T06:00:00Z',
      remote_request: receipt('completed', '3.2.6', '2026-11-13T06:30:00Z'),
    }), quiet);
    expect(model.status).toEqual({ kind: 'available', version: '3.2.8' });
    expect(model.latest).toBe('3.2.8');
  });

  it('gives way to a check that finished after it', () => {
    const model = modelFromDesktopRelay(relay({
      phase: 'available', latest: '3.2.7', has_update: true, checked_at: '2026-11-13T08:00:00Z',
      remote_request: receipt('failed', '3.2.7', '2026-11-13T07:30:00Z'),
    }), quiet);
    expect(model.status).toEqual({ kind: 'available', version: '3.2.7' });
  });

  it('still reports its outcome until the host checks again', () => {
    const model = modelFromDesktopRelay(relay({
      phase: 'available', latest: '3.2.7', has_update: true, checked_at: '2026-11-13T07:00:00Z',
      remote_request: receipt('failed', '3.2.7', '2026-11-13T07:30:00Z'),
    }), quiet);
    expect(model.status).toEqual({ kind: 'update-failed', reason: 'failed', retry: true });
  });
});

describe('a setting change on its way to the host', () => {
  it('shows the value asked for until the host answers', () => {
    // The relay reports any live request as `checking`.
    const model = modelFromDesktopRelay(relay({
      phase: 'checking', auto_update: false,
      control_request: { request_id: 'control-1', action: 'auto_update', enabled: true, phase: 'checking', error_code: null, updated_at: '2026-11-13T07:05:00Z' },
    }), quiet);
    expect(model.autoUpdate).toEqual({ enabled: true });
    expect(model.status).toEqual({ kind: 'current' });
  });
});

describe("the desktop app's own error", () => {
  const native = (state: Partial<DesktopUpdateState>): DesktopUpdateState => ({
    phase: 'error', latest: null, channel: 'stable', skippedVersion: null, interactive: true, remoteRequest: null, ...state,
  });

  it('uses this surface\'s accepted install outcome, not a bare error phase', () => {
    expect(modelFromDesktopState(native({}), { current: '3.2.6', installFailed: false }).status).toEqual({ kind: 'check-failed' });
    expect(modelFromDesktopState(native({}), { current: '3.2.6', installFailed: true }).status).toEqual({ kind: 'update-failed', reason: 'install' });
  });

  it('lets a remote terminal receipt remain authoritative', () => {
    expect(modelFromDesktopState(native({ remoteRequest: {
      requestId: 'request-1', target: '3.2.7', phase: 'failed', progress: null, errorCode: 'install_failed', updatedAt: '2026-11-13T07:00:00Z',
    } }), { current: '3.2.6', installFailed: false }).status).toEqual({ kind: 'update-failed', reason: 'install' });
  });
});

describe("a standalone Runtime's own report of an install", () => {
  const idle = { checking: false, installing: false, restarting: false, result: null, prereleases: true, checkedAt: null };
  const runtime = (install: VersionInfo['install']): VersionInfo => ({
    current: '3.2.8rc2', latest: '3.2.8rc4', has_update: true, error: null, install,
  });

  it('is running on a page that did not start it', () => {
    const started = '2026-11-20T07:03:17Z';
    expect(modelFromRuntime(runtime({ phase: 'installing', target: '3.2.8rc4', started_at: started }), idle).status)
      .toEqual({ kind: 'installing' });
    // The restart names the version the installer recorded, or the offered one when it recorded none.
    expect(modelFromRuntime(runtime({ phase: 'restarting', target: '3.2.8-rc.4', started_at: started }), idle).status)
      .toEqual({ kind: 'updated', version: '3.2.8rc4', restarting: true });
    expect(modelFromRuntime(runtime({ phase: 'restarting', target: null, started_at: started }), idle).status)
      .toEqual({ kind: 'updated', version: '3.2.8rc4', restarting: true });
  });

  it('offers the update again once nothing is reported', () => {
    expect(modelFromRuntime(runtime(null), idle).status).toEqual({ kind: 'available', version: '3.2.8rc4' });
    // A Runtime that predates the report sends no field at all.
    expect(modelFromRuntime(runtime(undefined), idle).status).toEqual({ kind: 'available', version: '3.2.8rc4' });
  });

  it('distinguishes installed_restart_blocked from install_failed and missing upgrade_result', () => {
    const blocked = { state: 'installed_restart_blocked' as const, installed_version: '3.2.11', running_version: '3.2.10' };
    // From GET /api/version after restart supervisor fails, even when instanceUpdateModel marks result.ok = false.
    expect(modelFromRuntime({ ...runtime(null), upgrade_result: blocked }, idle).status)
      .toEqual({ kind: 'restart-blocked' });
    expect(modelFromRuntime({ ...runtime(null), upgrade_result: blocked }, { ...idle, result: { ok: false, target: '3.2.11' } }).status)
      .toEqual({ kind: 'restart-blocked' });
    // From POST /api/upgrade synchronous restart scheduling failure (ok: true, restarting: false).
    expect(modelFromRuntime(runtime(null), { ...idle, result: { ok: true, target: '3.2.11', outcome: blocked } }).status)
      .toEqual({ kind: 'restart-blocked' });
    // Manual restart from the blocked state shows restarting (info), not green updated.
    expect(modelFromRuntime({ ...runtime(null), upgrade_result: blocked }, { ...idle, restarting: true }).status)
      .toEqual({ kind: 'restarting' });

    // A fresher server state clears a stale local blocked result (installed_and_running or current catches up).
    const running = { state: 'installed_and_running' as const, installed_version: '3.2.11', running_version: '3.2.11' };
    expect(modelFromRuntime(
      { current: '3.2.11', latest: '3.2.11', has_update: false, error: null, install: null, upgrade_result: running },
      { ...idle, result: { ok: true, target: '3.2.11', outcome: blocked } },
    ).status).toEqual({ kind: 'current', awaitingStable: false });
    expect(modelFromRuntime(
      { current: '3.2.11', latest: '3.2.11', has_update: false, error: null, install: null },
      { ...idle, result: { ok: true, target: '3.2.11', outcome: blocked } },
    ).status).toEqual({ kind: 'current', awaitingStable: false });

    // install_failed keeps today's failure state.
    const failed = { state: 'install_failed' as const, installed_version: null, running_version: '3.2.10' };
    expect(modelFromRuntime(runtime(null), { ...idle, result: { ok: false, target: '3.2.11', outcome: failed } }).status)
      .toEqual({ kind: 'update-failed', reason: 'install', retry: true });

    // installed_restart_pending and installed_and_running keep today's flow.
    const pending = { state: 'installed_restart_pending' as const, installed_version: '3.2.11', running_version: '3.2.10' };
    expect(modelFromRuntime(
      { ...runtime({ phase: 'restarting', target: '3.2.11', started_at: '2026-12-01T00:00:00Z' }), upgrade_result: pending },
      idle,
    ).status).toEqual({ kind: 'updated', version: '3.2.11', restarting: true });

    expect(modelFromRuntime(
      { current: '3.2.11', latest: '3.2.11', has_update: false, error: null, install: null, upgrade_result: running },
      idle,
    ).status).toEqual({ kind: 'current', awaitingStable: false });

    // Missing upgrade_result (old server) keeps today's failure/available behavior and never treats missing as success.
    expect(modelFromRuntime(runtime(null), { ...idle, result: { ok: false, target: '3.2.11' } }).status)
      .toEqual({ kind: 'update-failed', reason: 'install', retry: true });
    expect(modelFromRuntime(runtime(null), idle).status)
      .toEqual({ kind: 'available', version: '3.2.8rc4' });
  });
  it('maps self_update_block only when an offer is on screen, hides autoUpdate, keeps prereleases, and validates empty/unknown blocks', () => {
    const snapshot = windowsPipFixture.snapshot as VersionInfo;
    const fromSnapshot = modelFromRuntime(snapshot, { ...idle, prereleases: false, autoUpdate: true });
    expect(fromSnapshot.status).toEqual({
      kind: 'self-update-blocked',
      code: 'windows_pip_install',
      message: windowsPipFixture.snapshot.self_update_block.message,
    });
    expect(fromSnapshot.latest).toBe('3.2.13');
    expect(fromSnapshot.latestIsBlocked).toBe(true);
    expect(fromSnapshot.autoUpdate).toBeNull();
    expect(fromSnapshot.prereleases).toEqual({ enabled: false });

    // Up to date and failed-check states keep their ordinary status instead of showing the block note; autoUpdate stays hidden.
    const upToDate = modelFromRuntime({ ...snapshot, has_update: false, latest: '3.2.12' }, { ...idle, autoUpdate: true });
    expect(upToDate.status).toEqual({ kind: 'current', awaitingStable: false });
    expect(upToDate.latestIsBlocked).toBe(false);
    expect(upToDate.autoUpdate).toBeNull();

    const failedCheck = modelFromRuntime({ ...snapshot, has_update: false, latest: null, error: 'network' }, idle);
    expect(failedCheck.status).toEqual({ kind: 'check-failed' });
    expect(failedCheck.latestIsBlocked).toBe(false);

    // Yields to checking while a refresh is in flight.
    expect(modelFromRuntime(snapshot, { ...idle, checking: true }).status).toEqual({ kind: 'checking' });

    // Empty or blank blocks do not hide the offer or autoUpdate; unknown code with a non-blank message shows verbatim.
    for (const bad of [{}, { code: 'x' }, { code: 'x', message: '   ' }] as unknown as VersionInfo['self_update_block'][]) {
      expect(activeSelfUpdateBlock({ self_update_block: bad })).toBeNull();
      const ordinary = modelFromRuntime({ ...snapshot, self_update_block: bad }, { ...idle, autoUpdate: true });
      expect(ordinary.status).toEqual({ kind: 'available', version: '3.2.13' });
      expect(ordinary.latestIsBlocked).toBe(false);
      expect(ordinary.autoUpdate).toEqual({ enabled: true });
    }
    const futureMessage = '  Cannot update in place; use the installer.  ';
    const future = modelFromRuntime({
      ...snapshot,
      self_update_block: { code: 'future_code', message: futureMessage },
    }, { ...idle, autoUpdate: true });
    expect(future.status).toEqual({ kind: 'self-update-blocked', code: 'future_code', message: futureMessage });
    expect(future.autoUpdate).toBeNull();

    // POST /api/upgrade refusal parser: accepts known code or snapshot's own code; rejects other codes.
    expect(selfUpdateBlockFromUpgradeResult(windowsPipFixture.refusal)).toEqual({
      code: 'windows_pip_install',
      message: windowsPipFixture.refusal.message,
    });
    expect(selfUpdateBlockFromUpgradeResult({ ok: false, code: 'future_code', message: 'm' }, 'future_code')).toEqual({
      code: 'future_code',
      message: 'm',
    });
    expect(selfUpdateBlockFromUpgradeResult({ ok: false, code: 'future_code', message: 'm' })).toBeNull();
    expect(selfUpdateBlockFromUpgradeResult({ ok: false, code: 'no_update', message: 'Already up to date.' })).toBeNull();
  });

  it('maps auto_update_status paused only while auto-update is on, and clears it for other states, versions, or active flows', () => {
    const paused = {
      state: 'paused' as const,
      target_version: '3.2.8-rc.4',
      count: 3,
      reason: 'insufficient_free_space',
      next_attempt_at: null,
      required_bytes: 1024 * 1024 * 1024,
      available_bytes: 128 * 1024 * 1024,
      path: '/var/lib/avibe',
      cache_hint_eligible: true,
    };
    const idleOn = { ...idle, autoUpdate: true };
    // Matches the offered version across PEP 440 / SemVer normalization and exposes no space fields on the status.
    expect(modelFromRuntime({ ...runtime(null), auto_update_status: paused }, idleOn).status)
      .toEqual({ kind: 'auto-update-paused', version: '3.2.8rc4' });

    // Toggle OFF hides paused even if the snapshot still reports paused and auto_update: true.
    expect(modelFromRuntime({ ...runtime(null), auto_update: true, auto_update_status: paused }, { ...idle, autoUpdate: false }).status)
      .toEqual({ kind: 'available', version: '3.2.8rc4' });
    // Non-manager view (autoUpdate: null) follows the snapshot's auto_update flag and hides when false or absent.
    expect(modelFromRuntime({ ...runtime(null), auto_update: true, auto_update_status: paused }, idle).status)
      .toEqual({ kind: 'auto-update-paused', version: '3.2.8rc4' });
    expect(modelFromRuntime({ ...runtime(null), auto_update: false, auto_update_status: paused }, idle).status)
      .toEqual({ kind: 'available', version: '3.2.8rc4' });
    expect(modelFromRuntime({ ...runtime(null), auto_update_status: paused }, idle).status)
      .toEqual({ kind: 'available', version: '3.2.8rc4' });

    // Non-paused states and missing status stay on the ordinary available offer.
    for (const auto_update_status of [
      undefined,
      null,
      { state: 'ok' as const },
      { state: 'retrying' as const, target_version: '3.2.8rc4', count: 1, reason: 'install_failed', next_attempt_at: 1800000000 },
      { state: 'blocked_by_free_space' as const, target_version: '3.2.8rc4', count: 2, reason: 'insufficient_free_space', next_attempt_at: 1800000000, required_bytes: 1000, available_bytes: 100, path: '/tmp' },
    ]) {
      expect(modelFromRuntime({ ...runtime(null), auto_update_status }, idleOn).status)
        .toEqual({ kind: 'available', version: '3.2.8rc4' });
    }

    // A newer offered release clears the paused state even before the background checker rewrites state.
    expect(modelFromRuntime({ ...runtime(null), latest: '3.2.9', auto_update_status: paused }, idleOn).status)
      .toEqual({ kind: 'available', version: '3.2.9' });

    // Already up to date hides paused.
    expect(modelFromRuntime(
      { current: '3.2.8rc4', latest: '3.2.8rc4', has_update: false, error: null, install: null, auto_update_status: paused },
      idleOn,
    ).status).toEqual({ kind: 'current', awaitingStable: false });

    // Active installs, checks, and higher-priority outcomes supersede paused.
    expect(modelFromRuntime({ ...runtime(null), auto_update_status: paused }, { ...idleOn, installing: true }).status)
      .toEqual({ kind: 'installing' });
    expect(modelFromRuntime({ ...runtime(null), auto_update_status: paused }, { ...idleOn, checking: true }).status)
      .toEqual({ kind: 'checking' });
    expect(modelFromRuntime({ ...runtime(null), auto_update_status: paused }, { ...idleOn, result: { ok: false, target: '3.2.8rc4' } }).status)
      .toEqual({ kind: 'update-failed', reason: 'install', retry: true });
  });

  it('maps pythonRequirement instead of generic install failure and clears stale state when the target or running version changes', () => {
    const failed = { state: 'install_failed' as const, installed_version: null, running_version: '3.2.8rc2' };
    const requirement = { current: '3.10', minimum: '3.12', installer: 'posix' as const };
    const result = { ok: false, target: '3.2.8-rc.4', outcome: failed, pythonRequirement: requirement };

    // Matches the offered target across PEP 440 / SemVer normalization.
    expect(modelFromRuntime(runtime(null), { ...idle, result }).status)
      .toEqual({ kind: 'python-version-required', requirement });

    // Yields to checking instead of flashing generic install failure.
    expect(modelFromRuntime(runtime(null), { ...idle, checking: true, result }).status)
      .toEqual({ kind: 'checking' });

    // Target change clears the stale requirement cleanly back to available (never falling back to generic Retry).
    expect(modelFromRuntime({ ...runtime(null), latest: '3.2.9' }, { ...idle, result }).status)
      .toEqual({ kind: 'available', version: '3.2.9' });

    // Becoming up to date clears the stale requirement cleanly back to current.
    expect(modelFromRuntime(
      { current: '3.2.8rc4', latest: '3.2.8rc4', has_update: false, error: null, install: null },
      { ...idle, result },
    ).status).toEqual({ kind: 'current', awaitingStable: false });

    // Running version changing clears the stale requirement back to available for the new runtime.
    expect(modelFromRuntime({ ...runtime(null), current: '3.2.8rc3' }, { ...idle, result }).status)
      .toEqual({ kind: 'available', version: '3.2.8rc4' });

    // Absent/null pythonRequirement keeps the unchanged generic install failure with Retry.
    expect(modelFromRuntime(runtime(null), { ...idle, result: { ok: false, target: '3.2.8rc4', outcome: failed, pythonRequirement: null } }).status)
      .toEqual({ kind: 'update-failed', reason: 'install', retry: true });
  });
});

describe('a host-started install on a desktop-managed host', () => {
  const started = '2026-11-20T07:03:17Z';

  it('beats an old offer, terminal receipt, control error, or prior remote timeout', () => {
    const staleHost = relay({
      phase: 'available',
      latest: '3.2.7',
      has_update: true,
      remote_request: receipt('failed', '3.2.7', '2026-11-13T06:30:00Z'),
      control_request: {
        request_id: 'control-1', action: 'check', enabled: null, phase: 'failed',
        error_code: 'update_in_progress', updated_at: '2026-11-20T07:04:00Z',
      },
      install: { phase: 'installing', target: '3.2.8-rc.1', started_at: started },
    });
    const installing = modelFromDesktopRelay(staleHost, {
      requesting: false, error: 'update_in_progress', timedOut: true, disconnected: false,
    });
    expect(installing.status).toEqual({ kind: 'installing' });
    expect(installing.latest).toBe('3.2.8rc1');

    const restarting = modelFromDesktopRelay(
      { ...staleHost, install: { phase: 'restarting', target: null, started_at: started } },
      { requesting: false, error: null, timedOut: true, disconnected: true },
    );
    expect(restarting.status).toEqual({ kind: 'restarting' });
    expect(restarting.latest).toBe('3.2.7');

    // A host that drops offline while its last snapshot still said `installing` reads as restarting.
    const disconnectedInstalling = modelFromDesktopRelay(
      staleHost,
      { requesting: false, error: null, timedOut: false, disconnected: true },
    );
    expect(disconnectedInstalling.status).toEqual({ kind: 'restarting' });
  });

  it('reports timeout only when following that host install timed out', () => {
    const model = modelFromDesktopRelay(relay({
      phase: 'available', latest: '3.2.7', has_update: true,
      install: { phase: 'restarting', target: '3.2.7', started_at: started },
    }), { ...quiet, installTimedOut: true });
    expect(model.status).toEqual({ kind: 'update-failed', reason: 'timeout' });
    expect(model.latest).toBe('3.2.7');
  });
});

