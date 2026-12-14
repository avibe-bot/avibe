import { describe, expect, it, vi } from 'vitest';

import {
  scheduleUpgradeReload,
  UPGRADE_RELOAD_DELAY_MS,
  UPGRADE_RELOAD_MIGRATING_RECHECK_MS,
} from './upgradeReload';

describe('scheduleUpgradeReload', () => {
  it('waits 30 seconds after an upgrade requests a restart', async () => {
    vi.useFakeTimers();
    const reload = vi.fn();
    try {
      scheduleUpgradeReload(reload, (callback, delayMs) => setTimeout(callback, delayMs));

      expect(UPGRADE_RELOAD_DELAY_MS).toBe(30_000);
      await vi.advanceTimersByTimeAsync(29_999);
      expect(reload).not.toHaveBeenCalled();

      await vi.advanceTimersByTimeAsync(1);
      expect(reload).toHaveBeenCalledOnce();
    } finally {
      vi.useRealTimers();
    }
  });

  it('pauses the 30 s blind reload while migrating and fires once migration ends', async () => {
    vi.useFakeTimers();
    const reload = vi.fn();
    let migrating = true;
    try {
      scheduleUpgradeReload(reload, undefined, { isMigrating: () => migrating });

      // Well past 30 s while migrating: reload stays paused.
      await vi.advanceTimersByTimeAsync(90_000);
      expect(reload).not.toHaveBeenCalled();

      // Migration finishes: reload fires on the next recheck.
      migrating = false;
      await vi.advanceTimersByTimeAsync(UPGRADE_RELOAD_MIGRATING_RECHECK_MS);
      expect(reload).toHaveBeenCalledOnce();
    } finally {
      vi.useRealTimers();
    }
  });

  it('cancels a pending or migration-paused reload through real browser timers', async () => {
    vi.useFakeTimers();
    const reload = vi.fn();
    try {
      const cancel = scheduleUpgradeReload(reload, undefined, { isMigrating: () => true });
      await vi.advanceTimersByTimeAsync(UPGRADE_RELOAD_DELAY_MS);
      cancel();
      await vi.advanceTimersByTimeAsync(UPGRADE_RELOAD_MIGRATING_RECHECK_MS * 3);
      expect(reload).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it('does not pause when isMigrating is false', async () => {
    vi.useFakeTimers();
    const reload = vi.fn();
    try {
      scheduleUpgradeReload(reload, undefined, { isMigrating: () => false });

      await vi.advanceTimersByTimeAsync(UPGRADE_RELOAD_DELAY_MS);
      expect(reload).toHaveBeenCalledOnce();
    } finally {
      vi.useRealTimers();
    }
  });

  it('supersedes an earlier pending reload when scheduled again', async () => {
    vi.useFakeTimers();
    const firstReload = vi.fn();
    const secondReload = vi.fn();
    try {
      scheduleUpgradeReload(firstReload);
      await vi.advanceTimersByTimeAsync(10_000);
      scheduleUpgradeReload(secondReload);

      await vi.advanceTimersByTimeAsync(UPGRADE_RELOAD_DELAY_MS - 1);
      expect(firstReload).not.toHaveBeenCalled();
      expect(secondReload).not.toHaveBeenCalled();

      await vi.advanceTimersByTimeAsync(1);
      expect(firstReload).not.toHaveBeenCalled();
      expect(secondReload).toHaveBeenCalledOnce();
    } finally {
      vi.useRealTimers();
    }
  });
});
