import { describe, expect, it, vi } from 'vitest';

import {
  scheduleUpgradeReload,
  UPGRADE_RELOAD_ANSWER_MS,
  UPGRADE_RELOAD_DELAY_MS,
  UPGRADE_RELOAD_LOOK_MS,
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

  describe('when it can ask which version answers', () => {
    /** Answers by the second: a version, null for an answer that names none, undefined for no answer. */
    async function run(answers: (string | null | undefined)[], seconds: number, isMigrating?: (second: number) => boolean) {
      vi.useFakeTimers();
      const began = Date.now();
      const second = () => Math.round((Date.now() - began) / 1000);
      let reloadedAt: number | null = null;
      const answering = vi.fn(async () => {
        const answer = answers[Math.min(second(), answers.length - 1)];
        if (answer === undefined) throw new TypeError('no answer');
        return answer;
      });
      try {
        scheduleUpgradeReload(() => { reloadedAt ??= second(); }, undefined, {
          answering, from: '3.3.0', isMigrating: isMigrating && (() => isMigrating(second())),
        });
        await vi.advanceTimersByTimeAsync(seconds * 1000);
        return { reloadedAt, asked: answering.mock.calls.length };
      } finally {
        vi.useRealTimers();
      }
    }
    const old = '3.3.0';

    it('reloads the moment the new version answers', async () => {
      expect(await run([old, old, old, undefined, undefined, '3.3.1'], 20)).toEqual({ reloadedAt: 5, asked: 5 });
    });

    it('reloads when the same version is back after a moment without an answer', async () => {
      expect((await run([old, old, undefined, undefined, old], 20)).reloadedAt).toBe(4);
    });

    it('does not take one lost read for a restart', async () => {
      expect((await run([old, undefined, old, undefined, old], 25)).reloadedAt).toBeNull();
      expect((await run([old, undefined, old, undefined, undefined, old], 25)).reloadedAt).toBe(5);
    });

    it('does not count the time of a phone asleep, or of a migration, as looking', async () => {
      vi.useFakeTimers();
      const reload = vi.fn();
      const answering = vi.fn<() => Promise<string>>().mockRejectedValue(new TypeError('no answer'));
      let migrating = false;
      try {
        scheduleUpgradeReload(reload, undefined, { answering, from: old, isMigrating: () => migrating });
        await vi.advanceTimersByTimeAsync(5_000);
        vi.setSystemTime(Date.now() + 200_000);
        await vi.advanceTimersByTimeAsync(5_000);
        expect(reload).not.toHaveBeenCalled();
        await vi.advanceTimersByTimeAsync(100_000);
        migrating = true;
        await vi.advanceTimersByTimeAsync(300_000);
        migrating = false;
        await vi.advanceTimersByTimeAsync(100_000);
        expect(reload).not.toHaveBeenCalled();
        answering.mockResolvedValue('3.3.1');
        await vi.advanceTimersByTimeAsync(2_000);
        expect(reload).toHaveBeenCalledOnce();
      } finally {
        vi.useRealTimers();
      }
    });

    it('takes a refusal after that moment for an answer', async () => {
      expect((await run([old, undefined, undefined, null], 20)).reloadedAt).toBe(3);
    });

    it('waits while nothing answers, and gives up after two minutes', async () => {
      expect((await run([old, ...Array<undefined>(89).fill(undefined), '3.3.1'], 120)).reloadedAt).toBe(90);
      expect((await run([old, undefined], 119)).reloadedAt).toBeNull();
      expect((await run([old, undefined], 125)).reloadedAt).toBe(121);
    });

    it('goes on looking when a read hangs', async () => {
      vi.useFakeTimers();
      const reload = vi.fn();
      const answering = vi.fn<() => Promise<string>>().mockReturnValueOnce(new Promise(() => undefined)).mockResolvedValue(old);
      try {
        scheduleUpgradeReload(reload, undefined, { answering, from: old });
        await vi.advanceTimersByTimeAsync(UPGRADE_RELOAD_LOOK_MS + UPGRADE_RELOAD_ANSWER_MS);
        expect(reload).not.toHaveBeenCalled();
        await vi.advanceTimersByTimeAsync(UPGRADE_RELOAD_LOOK_MS);
        expect(reload).toHaveBeenCalledOnce();
      } finally {
        vi.useRealTimers();
      }
    });

    it('still reloads after 30 seconds when no sign of a restart was seen', async () => {
      expect((await run([old], 40)).reloadedAt).toBe(30);
      expect((await run([null], 40)).reloadedAt).toBe(30);
    });

    it('asks nothing while the database is migrated, and reloads once that is over', async () => {
      const { reloadedAt } = await run([old], 120, (second) => second >= 3 && second < 60);
      expect(reloadedAt).toBeGreaterThanOrEqual(60);
      expect(reloadedAt).toBeLessThanOrEqual(62);
    });
  });
});
