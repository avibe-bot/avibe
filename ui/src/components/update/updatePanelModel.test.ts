import { describe, expect, it } from 'vitest';
import type { VersionInfo } from '../../context/ApiContext';
import type { DesktopUpdateState } from '../../lib/desktopShell';
import { modelFromDesktopRelay, modelFromDesktopState, modelFromRuntime, programLayerCompareUrl, withProgramLayer } from './updatePanelModel';
import type { ProgramLayerStatus } from './types';
import { activeSelfUpdateBlock, relayAppOfferState, selfUpdateBlockFromUpgradeResult } from './versions';
import type { DesktopRemoteUpdatePhase, DesktopRemoteUpdateRequest, UpdateControlRequest } from './types';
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
      reason: 'install_failed',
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

    // A first failure without a known cause, and missing status, stay on the ordinary available offer.
    for (const auto_update_status of [
      undefined,
      null,
      { state: 'ok' as const },
      { state: 'retrying' as const, target_version: '3.2.8rc4', count: 1, reason: 'install_failed', next_attempt_at: 1800000000 },
      { state: 'retrying' as const, target_version: '3.2.8rc4', count: 2, reason: 'timeout', next_attempt_at: 1800000000 },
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

  it.each([
    ['process_limit', 'process-limit'],
    ['enospc', 'disk-space'],
    ['insufficient_free_space', 'disk-space'],
    ['permission_denied', 'requires-host'],
    ['network_unreachable', 'network'],
  ] as const)('names a known cause (%s) after a pressed install, an automatic one, a daily retry and an old pause', (code, reason) => {
    const on = { ...idle, autoUpdate: true };
    expect(modelFromRuntime(runtime(null), { ...idle, result: { ok: false, target: '3.2.8rc4', installFailure: code } }).status)
      .toEqual({ kind: 'update-failed', reason, retry: true });

    const state = code === 'insufficient_free_space' ? 'blocked_by_free_space' as const : 'retrying' as const;
    const known = { kind: 'update-failed', reason, retry: true, automatic: true };
    for (const auto_update_status of [
      { state, target_version: '3.2.8rc4', count: 1, reason: code, next_attempt_at: 1800000000 },
      { state, target_version: '3.2.8rc4', count: 3, reason: code, next_attempt_at: 1800000000 },
      { state: 'paused' as const, target_version: '3.2.8rc4', count: 3, reason: code, next_attempt_at: null },
    ]) {
      const info = { ...runtime(null), auto_update_status };
      expect(modelFromRuntime(info, on).status).toEqual(known);
      // Off, or for a release no longer on offer, it is not this offer's state.
      expect(modelFromRuntime(info, { ...on, autoUpdate: false }).status).toEqual({ kind: 'available', version: '3.2.8rc4' });
      expect(modelFromRuntime({ ...info, latest: '3.2.9' }, on).status).toEqual({ kind: 'available', version: '3.2.9' });
    }
  });

  it('calls no update paused that is tried again daily, and guesses no cause for an unknown code', () => {
    const daily = { state: 'retrying' as const, target_version: '3.2.8rc4', count: 3, next_attempt_at: 1800000000 };
    for (const reason of ['install_failed', 'timeout', 'a_future_code', undefined]) {
      expect(modelFromRuntime({ ...runtime(null), auto_update_status: { ...daily, reason } }, { ...idle, autoUpdate: true }).status)
        .toEqual({ kind: 'update-failed', reason: 'install', retry: true, automatic: true });
    }
    expect(modelFromRuntime(runtime(null), { ...idle, result: { ok: false, target: '3.2.8rc4', installFailure: 'a_future_code' } }).status)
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

  it('maps desktop_shell_reconnecting to the dedicated one-line reconnecting reason', () => {
    const checkReconnecting = modelFromDesktopRelay(relay({
      control_request: {
        request_id: 'local-1', action: 'check', enabled: null, phase: 'failed',
        error_code: 'desktop_shell_reconnecting', updated_at: '2026-11-20T07:05:00Z',
      },
    }), quiet);
    expect(checkReconnecting.status).toEqual({ kind: 'check-failed', reason: 'reconnecting' });

    const settingReconnecting = modelFromDesktopRelay(relay({
      control_request: {
        request_id: 'local-2', action: 'auto_update', enabled: true, phase: 'failed',
        error_code: 'desktop_shell_reconnecting', updated_at: '2026-11-20T07:05:00Z',
      },
    }), quiet);
    expect(settingReconnecting.status).toEqual({ kind: 'update-failed', reason: 'reconnecting' });

    const installReconnecting = modelFromDesktopRelay(relay({
      phase: 'available', latest: '3.2.7', has_update: true,
    }), { ...quiet, error: 'desktop_shell_reconnecting' });
    expect(installReconnecting.status).toEqual({ kind: 'update-failed', reason: 'reconnecting', retry: true });
  });
});

describe('program layers (withProgramLayer)', () => {
  const baseRelay = (info: Partial<VersionInfo> = {}) => modelFromDesktopRelay(relay({
    current: '3.3.0rc11',
    desktop_version: '3.3.0rc11',
    prereleases: true,
    ...info,
  }), quiet);
  const layer = (patch: Partial<ProgramLayerStatus> = {}): ProgramLayerStatus => ({
    active: null,
    sealed_version: '3.3.0rc11',
    ready: null,
    left: null,
    change: null,
    ...patch,
  });
  const ready = {
    name: '7305-ecea7b1e0362',
    version: '3.3.0rc11.post7305',
    touches: ['vault', 'sign-in'] as ('vault' | 'sign-in')[],
    changes: 4,
  };

  const view = (patch: Partial<{
    layerOffered: boolean;
    requesting: boolean;
    error: string | null;
    waiting: boolean;
    fromVersion: string | null;
    timedOut: boolean;
    followTimedOut: boolean;
  }> = {}) => ({
    layerOffered: false,
    requesting: false,
    error: null,
    waiting: false,
    fromVersion: null,
    timedOut: false,
    followTimedOut: false,
    ...patch,
  });

  it('changes nothing when program_layer is absent or null', () => {
    const base = baseRelay({ phase: 'available', latest: '3.3.0rc12', has_update: true });
    expect(withProgramLayer(base, undefined, '3.3.0rc11', view())).toBe(base);
    expect(withProgramLayer(base, null, '3.3.0rc11', view())).toBe(base);
  });

  it('uses current instead of desktop_version when a layer is running (point 1)', () => {
    const running = withProgramLayer(
      baseRelay({ current: '3.3.0rc11.post7301', desktop_version: '3.3.0rc11' }),
      layer({ active: '7301-aaaa11112222' }),
      '3.3.0rc11.post7301',
      view(),
    );
    expect(running.current).toBe('3.3.0rc11.post7301');

    // Sealed app running keeps model.current unchanged.
    const sealed = withProgramLayer(
      baseRelay({ current: '3.3.0rc11', desktop_version: '3.3.0rc11' }),
      layer({ active: null }),
      '3.3.0rc11',
      view(),
    );
    expect(sealed.current).toBe('3.3.0rc11');
  });

  it('settles a completed app remote_request against sealed_version while running a layer (finding 1)', () => {
    const withCompletedApp = modelFromDesktopRelay(relay({
      current: '3.3.0rc12.post7400',
      desktop_version: '3.3.0rc12',
      phase: 'current',
      checked_at: '2026-11-13T08:00:00Z',
      remote_request: receipt('completed', '3.3.0-rc.12', '2026-11-13T07:00:00Z'),
      program_layer: layer({
        active: '7400-aaaa11112222',
        sealed_version: '3.3.0rc12',
      }),
    }), quiet);
    // Settled and superseded by the later check -> `current`, NOT `verifying`.
    expect(withCompletedApp.status).toEqual({ kind: 'current' });
    const layered = withProgramLayer(
      withCompletedApp,
      layer({ active: '7400-aaaa11112222', sealed_version: '3.3.0rc12' }),
      '3.3.0rc12.post7400',
      view(),
    );
    expect(layered.current).toBe('3.3.0rc12.post7400');
    expect(layered.status).toEqual({ kind: 'current' });
  });

  it('offers a ready layer with compare link from sealed release tag or active layer hash (point 2)', () => {
    const fromSealed = withProgramLayer(baseRelay(), layer({ ready }), '3.3.0rc11', view({ layerOffered: true }));
    expect(fromSealed.latest).toBe('3.3.0rc11.post7305');
    expect(fromSealed.latestUrl).toBe('https://github.com/avibe-bot/avibe/compare/gh-v3.3.0rc11...ecea7b1e0362');
    expect(fromSealed.status).toEqual({
      kind: 'available',
      version: '3.3.0rc11.post7305',
      layer: { name: ready.name, changes: 4, touches: ['vault', 'sign-in'] },
    });

    const fromActive = withProgramLayer(
      baseRelay({ current: '3.3.0rc11.post7301' }),
      layer({ active: '7301-aaaa11112222', ready }),
      '3.3.0rc11.post7301',
      view({ layerOffered: true }),
    );
    expect(fromActive.latestUrl).toBe('https://github.com/avibe-bot/avibe/compare/aaaa11112222...ecea7b1e0362');
    expect(programLayerCompareUrl({ active: null, sealed_version: '3.3.0' }, ready))
      .toBe('https://github.com/avibe-bot/avibe/compare/v3.3.0...ecea7b1e0362');
  });

  it('handles changing, completion after update, failure, and timeout on changing (point 4 & finding 2)', () => {
    const fullLayer = layer({
      active: '7301-aaaa11112222',
      ready,
    });

    // Requesting, waiting, or server-reported `change === "changing"` (while not timed out):
    // restarting state with Update hidden.
    for (const [patch, v] of [
      [{}, view({ layerOffered: true, requesting: true, fromVersion: '3.3.0rc11.post7301' })],
      [{}, view({ layerOffered: true, waiting: true, fromVersion: '3.3.0rc11.post7301' })],
      [{ change: 'changing' as const }, view({ layerOffered: true })],
    ] as const) {
      const m = withProgramLayer(baseRelay({ current: '3.3.0rc11.post7301' }), { ...fullLayer, ...patch }, '3.3.0rc11.post7301', v);
      expect(m.status).toEqual({ kind: 'restarting' });
      expect(m.latest).toBeNull();
    }

    // Updated to a new layer.
    const updated = withProgramLayer(
      baseRelay({ current: '3.3.0rc11.post7305' }),
      layer({ active: ready.name }),
      '3.3.0rc11.post7305',
      view({ fromVersion: '3.3.0rc11.post7301' }),
    );
    expect(updated.status).toEqual({ kind: 'updated', version: '3.3.0rc11.post7305' });

    // Host reports `change === "failed"` after a press on this page -> update-failed.
    const failedUpdate = withProgramLayer(
      baseRelay({ current: '3.3.0rc11.post7301' }),
      { ...fullLayer, change: 'failed' },
      '3.3.0rc11.post7301',
      view({ layerOffered: true, fromVersion: '3.3.0rc11.post7301' }),
    );
    expect(failedUpdate.status).toEqual({ kind: 'update-failed', reason: 'failed', retry: true });

    // Stale `change === "failed"` without a press on this page does not hijack the panel.
    const unpressedFailed = withProgramLayer(
      baseRelay({ current: '3.3.0rc11.post7301' }),
      { ...fullLayer, change: 'failed' },
      '3.3.0rc11.post7301',
      view({ layerOffered: true }),
    );
    expect(unpressedFailed.status?.kind).toBe('available');

    // Timed out after 2 minutes without answer while last snapshot still said `change: "changing"` (pressing AND observing).
    const timedOutPressing = withProgramLayer(
      baseRelay({ current: '3.3.0rc11.post7301' }),
      { ...fullLayer, change: 'changing' },
      '3.3.0rc11.post7301',
      view({ layerOffered: true, fromVersion: '3.3.0rc11.post7301', timedOut: true }),
    );
    expect(timedOutPressing.status).toEqual({ kind: 'update-failed', reason: 'failed', retry: true });

    const timedOutObserving = withProgramLayer(
      baseRelay({ current: '3.3.0rc11.post7301' }),
      { ...fullLayer, change: 'changing' },
      '3.3.0rc11.post7301',
      view({ layerOffered: true, followTimedOut: true }),
    );
    expect(timedOutObserving.status).toEqual({ kind: 'update-failed', reason: 'failed' });
  });

  it('maps refusal errors to the existing failures (point 5)', () => {
    const cases: Array<[string, string]> = [
      ['update_in_progress', 'busy'],
      ['no_update_available', 'gone'],
      ['not_desktop_managed', 'not-managed'],
      ['disk_full', 'disk-full'],
      ['not_available', 'failed'],
      ['unexpected_error', 'failed'],
    ];
    for (const [error, expected] of cases) {
      const m = withProgramLayer(
        baseRelay(),
        layer({ ready }),
        '3.3.0rc11',
        view({ layerOffered: true, error, fromVersion: '3.3.0rc11' }),
      );
      expect(m.status).toMatchObject({ kind: 'update-failed', reason: expected });
    }
  });

  it('shows gold left note for layer-failed or withdrawn only when nothing newer is happening (point 6 & finding 8a)', () => {
    const failed = withProgramLayer(
      baseRelay(),
      layer({ left: { version: '3.3.0rc11.post7303', why: 'failed' } }),
      '3.3.0rc11',
      view(),
    );
    expect(failed.status).toEqual({ kind: 'layer-failed', version: '3.3.0rc11.post7303' });

    const withdrawn = withProgramLayer(
      baseRelay(),
      layer({ left: { version: '3.3.0rc11.post7303', why: 'withdrawn' } }),
      '3.3.0rc11',
      view(),
    );
    expect(withdrawn.status).toEqual({ kind: 'withdrawn', version: '3.3.0rc11.post7303' });

    const nullVersion = withProgramLayer(
      baseRelay(),
      layer({ left: { version: null, why: 'withdrawn' } }),
      '3.3.0rc11',
      view(),
    );
    expect(nullVersion.status).toEqual({ kind: 'withdrawn', version: null });

    // A ready layer supersedes `left`.
    const withNewerReady = withProgramLayer(
      baseRelay(),
      layer({ ready, left: { version: '3.3.0rc11.post7303', why: 'failed' } }),
      '3.3.0rc11',
      view({ layerOffered: true }),
    );
    expect(withNewerReady.status?.kind).toBe('available');

    // A newer desktop app update supersedes `left`.
    const withNewerApp = withProgramLayer(
      baseRelay({ phase: 'available', latest: '3.3.0rc12', has_update: true }),
      layer({ left: { version: '3.3.0rc11.post7303', why: 'withdrawn' } }),
      '3.3.0rc11',
      view(),
    );
    expect(withNewerApp.status).toEqual({ kind: 'available', version: '3.3.0rc12' });
  });

  it('obeys the container layerOffered decision so app offer or app update-failed stands before ready layer (point 7 & finding 3)', () => {
    // Container decided layerOffered=false (newer app RC): app update offered exactly as today.
    const appNewer = withProgramLayer(
      baseRelay({ current: '3.3.0rc11.post7301', phase: 'available', latest: '3.3.0rc12', has_update: true }),
      layer({ active: '7301-aaaa11112222', ready }),
      '3.3.0rc11.post7301',
      view({ layerOffered: false }),
    );
    expect(appNewer.status).toEqual({ kind: 'available', version: '3.3.0rc12' });
    expect(appNewer.latest).toBe('3.3.0rc12');
    expect(appNewer.latestUrl).toBeUndefined();
    expect(appNewer.programOffer).toBeNull();

    // Container decided layerOffered=false because app status is `update-failed`: app failure stands before ready layer.
    const appFailed = withProgramLayer(
      baseRelay({
        phase: 'available',
        latest: '3.3.0rc12',
        has_update: true,
        remote_request: receipt('failed', '3.3.0rc12', '2026-11-13T07:30:00Z'),
      }),
      layer({ ready }),
      '3.3.0rc11',
      view({ layerOffered: false }),
    );
    expect(appFailed.status).toEqual({ kind: 'update-failed', reason: 'failed', retry: true });
    expect(appFailed.programOffer).toBeNull();

    // Container decided layerOffered=true: layer offer wins.
    const layerNewer = withProgramLayer(
      baseRelay({ phase: 'available', latest: '3.3.0rc11', has_update: true }),
      layer({ ready }),
      '3.3.0rc11',
      view({ layerOffered: true }),
    );
    expect(layerNewer.latest).toBe('3.3.0rc11.post7305');
    expect(layerNewer.status?.kind).toBe('available');
    expect(layerNewer.programOffer).toEqual(ready);
  });
});

describe('relayAppOfferState parity with modelFromDesktopRelay', () => {
  const CHECKED_AT = '2026-11-13T07:00:00Z';
  const OLDER = '2026-11-13T06:00:00Z';
  const MIDDLE = '2026-11-13T07:30:00Z';
  const NEWER = '2026-11-13T08:00:00Z';

  const INSTALLING_KINDS = new Set([
    'requesting',
    'awaiting-host',
    'downloading',
    'installing',
    'restarting',
    'verifying',
    'database-migrating',
  ]);

  function assertParity(info: VersionInfo, view: {
    requesting: boolean;
    error: string | null;
    timedOut: boolean;
    disconnected: boolean;
    installTimedOut?: boolean;
    migrating?: boolean;
  }) {
    const model = modelFromDesktopRelay(info, view);
    const offer = relayAppOfferState(info, view);
    const kind = model.status?.kind;
    const expected = kind && INSTALLING_KINDS.has(kind)
      ? { appInstallActive: true, appUpdateFailed: false, appAvailableVersion: null }
      : kind === 'update-failed'
        ? { appInstallActive: false, appUpdateFailed: true, appAvailableVersion: null }
        : kind === 'available'
          ? { appInstallActive: false, appUpdateFailed: false, appAvailableVersion: model.latest }
          : { appInstallActive: false, appUpdateFailed: false, appAvailableVersion: null };
    expect(offer, JSON.stringify({ info, view, status: model.status })).toEqual(expected);
  }

  it('matches modelFromDesktopRelay across all combinations of offer, phase, install, remote_request, control_request, and view flags', () => {
    const offers: Array<Pick<VersionInfo, 'has_update' | 'latest'>> = [
      { has_update: false, latest: null },
      { has_update: true, latest: '3.2.8' },
      { has_update: true, latest: '3.2.6' },
    ];
    const phases: Array<VersionInfo['phase']> = [null, 'current', 'available', 'disabled', 'error', 'checking'];
    const installs: Array<VersionInfo['install']> = [
      null,
      { phase: 'installing', target: '3.2.8', started_at: MIDDLE },
      { phase: 'restarting', target: '3.2.8', started_at: MIDDLE },
    ];
    const allRemotePhases: DesktopRemoteUpdatePhase[] = [
      'requested', 'acknowledged', 'checking', 'awaiting_host', 'downloading',
      'installing', 'restarting', 'completed', 'failed', 'declined', 'expired',
    ];
    const remoteRequests: Array<DesktopRemoteUpdateRequest | null> = [
      null,
      ...allRemotePhases.flatMap((phase) => [
        { request_id: 'r1', target: phase === 'completed' ? '3.2.6' : '3.2.8', phase, progress: phase === 'downloading' ? 50 : null, error_code: phase === 'failed' ? 'install_failed' : null, updated_at: OLDER },
        { request_id: 'r1', target: phase === 'completed' ? '3.2.6' : '3.2.8', phase, progress: phase === 'downloading' ? 50 : null, error_code: phase === 'failed' ? 'install_failed' : null, updated_at: MIDDLE },
      ]),
      // Unsettled completed receipt (target does not match current).
      { request_id: 'r1', target: '3.2.8', phase: 'completed', progress: null, error_code: null, updated_at: MIDDLE },
    ];
    const controlActions: Array<UpdateControlRequest['action']> = ['check', 'prereleases', 'auto_update'];
    const controlPhases: Array<UpdateControlRequest['phase']> = ['checking', 'completed', 'failed', 'expired'];
    const controlErrors: Array<string | null> = [null, 'update_in_progress', 'desktop_shell_unavailable', 'request_failed'];
    const controlRequests: Array<UpdateControlRequest | null> = [
      null,
      ...controlActions.flatMap((action) => controlPhases.flatMap((phase) => (
        phase === 'failed' || phase === 'expired'
          ? controlErrors.flatMap((error_code) => [
            { request_id: 'c1', action, enabled: action === 'check' ? null : true, phase, error_code, updated_at: OLDER },
            { request_id: 'c1', action, enabled: action === 'check' ? null : true, phase, error_code, updated_at: NEWER },
          ])
          : [
            { request_id: 'c1', action, enabled: action === 'check' ? null : true, phase, error_code: null, updated_at: OLDER },
            { request_id: 'c1', action, enabled: action === 'check' ? null : true, phase, error_code: null, updated_at: NEWER },
          ]
      ))),
    ];
    const views = [
      { requesting: false, error: null, timedOut: false, disconnected: false, installTimedOut: false, migrating: false },
      { requesting: true, error: null, timedOut: false, disconnected: false, installTimedOut: false, migrating: false },
      { requesting: false, error: 'update_in_progress', timedOut: false, disconnected: false, installTimedOut: false, migrating: false },
      { requesting: false, error: null, timedOut: true, disconnected: false, installTimedOut: false, migrating: false },
      { requesting: false, error: null, timedOut: false, disconnected: true, installTimedOut: false, migrating: false },
      { requesting: false, error: null, timedOut: false, disconnected: false, installTimedOut: true, migrating: false },
      { requesting: false, error: null, timedOut: false, disconnected: false, installTimedOut: false, migrating: true },
      { requesting: false, error: 'request_failed', timedOut: true, disconnected: true, installTimedOut: true, migrating: false },
    ];

    let checked = 0;
    // Sweep 1: all offers × phases × installs × all 11 remote_request phases (older/newer/unsettled) × all view flags.
    for (const offer of offers) {
      for (const phase of phases) {
        for (const install of installs) {
          for (const remote_request of remoteRequests) {
            for (const v of views) {
              assertParity(relay({ ...offer, phase, install, remote_request, checked_at: CHECKED_AT }), v);
              checked += 1;
            }
          }
        }
      }
    }

    // Sweep 2: all control_request actions/phases/errors/timestamps × representative remote_requests × offers × phases × views.
    const repRemotes: Array<DesktopRemoteUpdateRequest | null> = [
      null,
      { request_id: 'r1', target: '3.2.8', phase: 'downloading', progress: 40, error_code: null, updated_at: MIDDLE },
      { request_id: 'r1', target: '3.2.6', phase: 'completed', progress: null, error_code: null, updated_at: MIDDLE },
      { request_id: 'r1', target: '3.2.8', phase: 'failed', progress: null, error_code: 'install_failed', updated_at: MIDDLE },
      { request_id: 'r1', target: '3.2.8', phase: 'checking', progress: null, error_code: null, updated_at: MIDDLE },
    ];
    for (const control_request of controlRequests) {
      for (const remote_request of repRemotes) {
        for (const offer of offers) {
          for (const phase of phases) {
            for (const v of [views[0], views[1], views[2], views[4], views[6]]) {
              assertParity(relay({ ...offer, phase, remote_request, control_request, checked_at: CHECKED_AT }), v);
              checked += 1;
            }
          }
        }
      }
    }
    expect(checked).toBeGreaterThan(20_000);
  });
});

