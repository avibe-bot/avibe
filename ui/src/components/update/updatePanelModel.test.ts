import { describe, expect, it } from 'vitest';
import type { VersionInfo } from '../../context/ApiContext';
import type { DesktopUpdateState } from '../../lib/desktopShell';
import { modelFromDesktopRelay, modelFromDesktopState, modelFromRuntime } from './updatePanelModel';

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

